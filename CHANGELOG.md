# Changelog

All notable changes to this fork are documented here. This fork is based on
[Migux13/enchufado](https://github.com/Migux13/enchufado) (MIT); the v1.x
releases build on this fork's own [1.0.0-fork](#100-fork--2026-09-17).

## [1.4.0-fork] - 2026-12-27

Combines the 2026-12 hardening pass (`REVIEW-2026-12.md`, 15 bug fixes) with
Datadis quota protection, real-time PVPC + 2.0TD tariff sensors, action
buttons, CI, and a ready-to-use Energy dashboard. Suite: **196 passed**.

### Added

- **Datadis quota protection (`datadis.py`, `coordinator.py`):**
  - Bare HTTP `429` (without `Retry-After`) now fails fast on attempt 1 (0 retries) and locks `quota_blocked_until` until next Madrid midnight; `429` with `Retry-After` retries at most once (clamped to 60 s). Login `429` also respects and sets the quota window.
  - Persists the Datadis JWT (with `exp` decoding, `0600` permissions) and `last_fetch_at` in `datadis_quota_state.json`, eliminating redundant logins and startup/reload re-fetches via a 12-hour non-forced cooldown when local data exists.
  - Limits incomplete-day truncation in `_read_energy_file()` to a 7-day recent grace window so a permanently missing hour from months ago never wipes history and triggers daily full-history Datadis re-fetches.
  - Exposes `datadis_last_fetch_at` and `datadis_cooldown_remaining_s` in `diagnostics.py`.
- **Spanish 2.0TD tariff engine & live PVPC (`tariff.py`, `sensor.py`, `button.py`):**
  - 8 native sensors attached to the `Enchufado` device: `pvpc_price`, `tariff_period` (`p1`/`p2`/`p3` with weekends & Spanish national holidays), `pvpc_cheapest_hour` (with `best_2h_window`/`best_3h_window`), `current_bill`, `projected_bill`, `monthly_consumption` (with P1/P2/P3 breakdown), `p3_valley_share`, and `last_data_date`.
  - Live today/tomorrow PVPC caching (`pvpc_live_cache.json`) via ESIOS/REE at startup, 20:20 & 20:45 Madrid, and hourly `:00:05` local state ticks — **0 Datadis calls**.
  - 3 diagnostic buttons (`import_data`, `refresh_pvpc`, `reprocess_data`).
  - Legacy `enchufado.current_bill` state and `number.enchufado_facturas_a_mostrar` remain 100% backwards-compatible.
- **CI & Observatory dashboard:** Added `.github/workflows/ci.yml` (`pytest`, `hacs/action`, `hassfest`) and `dashboards/enchufado.yaml`.

### Included from 2026-12 review pass (`REVIEW-2026-12.md`)

### Fixed

- **Reauth was shadowed by the options flow.** The options flow stores
  credentials in `entry.options`, which win over `entry.data` in the setup
  merge; reauth only updated `entry.data`, so a previously saved options
  password kept winning and the form prefilled the stale username. Reauth now
  prefills the effective config, drops the stale credential keys from
  `entry.options` and triggers a single reload (the update listener already
  reloads; the old call scheduled a second one).
- **Malformed quota-state JSON crashed entry setup.** A file containing valid
  JSON that is not a `{blocked_until: number}` object (list, null, string)
  raised `AttributeError`/`TypeError` out of `load_quota_state()`.
- **Quota reset was one hour off on DST days.** `_next_midnight()` used
  `midnight + 86400 s`; it now uses the next Madrid calendar day.
- **Datadis health signals were wrong in several paths.** A 401/403 after the
  token refresh left `last_error` empty (no repair issue, no reauth); a
  malformed 200 payload (non-JSON or dict without `timeCurve`) also looked
  healthy; and a login network/5xx/HTML failure was reported as `"auth"`,
  prompting the user for a new password during an outage. Login now reports
  `"auth"` (401/403), `"quota"` (persistent 429) or `"network"` (connectivity,
  5xx, unexpected body).
- **A 429 carrying `Retry-After` locked the daily quota until midnight.** Only
  a repeated 429 *without* `Retry-After` now sets the daily quota window.
- **Day completeness accepted any 23-hour day.** Expected hours now follow the
  real Madrid day length (23/24/25 h), so a partial normal day is re-fetched
  instead of being kept as complete.
- **Billing period boundaries assumed a 24-hour day.** `get_bill` ended at
  `end_date midnight + 86399 s`, leaking the next day's 00:00 on
  spring-forward days and dropping the 25th hour on fall-back days.
- **The previous month's bill never included its final days.** A stored
  period's `end_date` was only refreshed while it was the current calendar
  month, freezing it at `today - 2` (Datadis' delay) when the month closed.
  Periods are now extended whenever their data range grows, and their cost is
  cleared only then; an unchanged range no longer re-simulates the current
  month on every cycle.
- **CNMC error logs leaked the zip code.** Exception text can embed the CNMC
  URL (`codigoPostal=...`); query strings are now redacted via the shared
  `util.redact_url` (also used by Datadis).
- **CNMC upload status was ignored.** A non-200 upload could be parsed as a
  file id and followed by a bogus bill request; non-200 now leaves the period
  unpriced.
- **CNMC accepted a missing hour.** The gap check allowed exactly 2 h
  (one missing hour), producing a silently undercounted bill; any gap > 1 h
  now skips the period.
- **`madrid_timestamp()` relabeled aware datetimes** instead of converting
  them.
- **Legacy file adoption could abort setup.** An `OSError` moving legacy
  CSV/quota files now logs a warning and lets setup continue.
- **Background import/reprocess failures were swallowed** as "Task exception
  was never retrieved"; the done-callbacks now log the exception and still
  release `import_running` / run a queued forced import.
- **Time-of-day flaky test**: the scheduled-import test fired 06:30 UTC while
  the tracker schedules in the HA local timezone.

### Changed

- Reauth clears the stale `datadis_user`/`datadis_password` keys from
  `entry.options` so `{**entry.data, **entry.options}` resolves to the new
  credentials.
- A month with a missing consumption hour is left unpriced instead of being
  simulated with an undercounted curve.
- The current month's bill is re-simulated only when its consumption range
  grew (or on a forced import), not on every import cycle.

## [1.3.0-fork] — 2026-10-28

Full audit of the integration by **Antigravity CLI** (`agy`, model
`gemini-4-argon-medium`) in read-only plan mode, followed by an implementation
pass and a structural refactor driven by the same review. 22 commits, suite at
**155 passed / 0 failed** on Home Assistant 2026.10.4 and Python 3.14.9. No
entity IDs, statistic IDs or CSV formats changed: existing installations
upgrade in place.

### Fixed

- **Credentials saved in the options flow were ignored.** The options flow
  wrote to `entry.options` while `async_setup_entry` only read `entry.data`, so
  re-entering the Datadis password or adding an ESIOS token from *Configure* had
  no effect after the reload. Setup now merges `{**entry.data, **entry.options}`.
- **Blocking `open()` in the event loop.** Loading and persisting the Datadis
  quota window used synchronous I/O inside the loop (flagged by HA 2026 as
  blocking I/O); it now runs in the executor and writes atomically
  (`tmp` + `fsync` + `os.replace`).
- **An active 429 quota window was reported as an authentication failure**, so
  Repairs asked users to change a perfectly valid password. `consumptions()`
  now short-circuits with `last_error = "quota"` and makes no HTTP request.
- **Late PVPC prices never repaired cost statistics already published at
  0.00 €.** Price keys are compared before/after each download and a full
  rebuild is forced when a new price falls in an already-published hour.
- **CNMC rewrote the billing period date range**, which broke the identity key
  of `billing_periods.csv` and produced endless duplicate periods.
- **Personal data leaked into logs**: CUPS, authorized NIF, zip code, user and
  ESIOS token appeared in DEBUG logs and in aiohttp exception traces (which
  embed the query string). Sensitive keys are now excluded, CUPS is masked
  (`ES0021***78AB`) and URLs are redacted before logging.
- **The last day of the CSV was never validated**, so a partial last day was
  accepted as complete. The completeness check now also runs on loop exit and
  accepts 23/24/25-hour days.
- **The duplicated hour of the October DST change was lost** (25-hour day, or a
  distributor emitting `"25:00"`). Timestamps are now computed as local
  midnight plus the hour index on the real timeline.
- **Race between `reprocess_energy_data` and `import_energy_data`** and loss of
  `force=True`; reprocess is now rejected while an import runs and forced
  imports are queued and executed from the done-callback.
- **No retries on transient ESIOS failures**: `REE.pvpc` now retries 429/5xx/
  network errors three times with exponential backoff (401/403 are not retried).
- **`save_billing_periods` was not atomic**; same `tmp` + `fsync` +
  `os.replace` treatment as the quota state.
- **`enchufado.current_bill` was not cleaned up on unload**, leaving a ghost
  state after removing the integration.
- **Redundant `enchufado:bill` re-insertion on every cycle** and a month start
  misaligned with the local timezone; the statistic is now published only on
  change/force/startup and its `start` is Madrid midnight.
- **Outdated log message** when the ESIOS token is missing (pointed at
  reinstalling instead of *Configure*).
- **`number.py` passed `update_before_add=True`** for an entity with no
  `async_update`.

### Added

- **Redacted diagnostics download** (`diagnostics.py`) using
  `async_redact_data` for user, password, NIF, token, CUPS, zip code and
  `unique_id`, plus integration health (last errors, quota window) and
  CSV size/mtime for support.
- **Reauthentication flow**: a Datadis 401 now triggers `async_step_reauth`
  (validates the new password against the API and reloads the entry) instead of
  only raising a passive repair issue. Strings in `strings.json`, `en.json`
  and `es.json`.
- **CUPS as config-entry `unique_id`** with `_abort_if_unique_id_configured()`,
  preventing duplicate entries for the same supply point.
- **Per-entry isolation**: one coordinator and one HA-managed
  `aiohttp` session per config entry, per-entry repair issue IDs
  (`..._<entry_id>`) and per-entry data directories
  (`<config>/enchufado/<entry_id>`). Legacy `energy_data.csv`,
  `billing_periods.csv` and `datadis_quota_state.json` are adopted with
  `os.replace` on first setup, so the local history is kept without
  re-downloading.

### Changed

- `EnchufadoCoordinator` is no longer a singleton reconfigured through
  `set_config`: a new instance is built per setup and published in
  `entry.runtime_data`. Module-level state in `datadis`, `ree` and `cnmc` is
  gone; clients receive the session by injection and never close a session they
  do not own.
- Services and the 06:30 tracker are registered once per domain and iterate the
  loaded entries; unloading the last entry removes services, tracker and
  `enchufado.current_bill`.
- Old repair issue IDs without an entry suffix are cleaned once at setup.

### Internal

- Test harness repaired for HA 2026.x (`runtime_data`, `StatisticData` as a
  `TypedDict`, read-only `config_entry` in options flows) and the two legacy
  offline harnesses (`test_fixes_offline.py`, `test_pass2_offline.py`, 46
  tests) consolidated onto `pytest-homeassistant-custom-component`: 16 exact
  duplicates removed, 30 ported 1:1 with their assertions preserved.

[1.3.0-fork]: https://github.com/pisolutions-es/enchufado/releases/tag/v1.3.0-fork

## [1.2.0-fork] — 2026-10-02

Second fix pass from the REVIEW-CRITICAL-2026-10 audit (the CRITICAL-1 and
MAJOR-1/3/5 findings were fixed in 1.1.1-fork). No entity IDs, statistic IDs
or config-entry data were changed: existing installations upgrade in place
with no user action.

### Added
- **Options flow for credentials**: the `datadis_auth_failed` repair issue
  now points at a flow that actually exists. Go to Settings → Devices &
  Services → Enchufado → ⚙️ Configure to re-enter the Datadis
  username/password (validated against the API before saving), the
  authorized NIF or the ESIOS-REE token — no need to delete and re-add the
  integration. Blank fields keep the stored value; saving reloads the entry
  automatically. `esios_token_rejected` and `esios_token_missing` copy
  updated accordingly.
- **Complete English translations** (`translations/en.json`): the setup
  wizard, the options flow and every repair issue are now available in
  English. `strings.json` is now the canonical English source (it
  previously mixed a Spanish wizard with English repair copy); `es.json`
  carries the full Spanish set.

### Changed
- **REE and CNMC reuse one shared aiohttp session** instead of opening a
  short-lived `ClientSession` per request (a force import used to open ~26
  REE sessions plus up to 5 CNMC ones). Timeouts are unchanged and the
  sessions are closed on integration unload.
- `manifest.json` now points `documentation`, `issue_tracker` and
  `codeowners` at the pisolutions-es fork (upstream remains credited in
  `FORK-NOTE.md`, `NOTICE` and the source headers).

### Fixed
- **Statistics-resume hardening (MAJOR-2)**: the incremental-resume fast
  path no longer raises when the recorder returns an empty
  `get_last_statistics` payload or no rows from
  `statistics_during_period` — it falls back to the full-history rebuild
  instead of crashing the import cycle. The branch is now covered by
  behavior tests: resume from the recorder's last point, the float-epoch
  `start` contract, both nothing-to-resume fallbacks and the
  UTC/Madrid date-mismatch (day-boundary) rebuild.
- **README accuracy**: the number entity is
  `number.enchufado_facturas_a_mostrar` (the documented
  `number.facturas_a_mostrar` does not exist); the daily schedule is
  documented as 6:30 plus a 0–60 min jitter; and the privacy note spells
  out that the CNMC simulation uploads the full hourly consumption curve
  (including the CUPS) to comparador.cnmc.gob.es.

### Notes for users of the fork
- Existing entries need no action. To change credentials from now on, use
  the gear icon on the Enchufado card instead of deleting the integration.
- The offline test suite (stdlib `unittest`, no homeassistant needed)
  grew to 30 tests: `python3 -m unittest tests.test_pass2_offline -v`.
  The repo-style pytest suite requires pytest-homeassistant-custom-component
  and runs on CI hosts only.

## [1.1.1-fork] — 2026-10-02

Robustness release from the critical code review of 2026-10-02
(`REVIEW-CRITICAL-2026-10.md`): fixes the one availability bug that could
silently stop all data collection, and the data-loss path that could destroy
two years of cached history. No entity IDs, statistic IDs or config-entry
data were changed: existing installations upgrade in place with no user
action.

### Fixed
- **Unbounded `Retry-After` retry loop (CRITICAL-1)**: a Datadis 429/5xx that
  kept carrying a `Retry-After` header made the client retry forever (each
  sleep up to 1 hour), permanently wedging the import task — the
  `import_running` guard never cleared, so every later trigger (daily 06:30
  schedule, service calls, setup) was silently skipped until an HA restart.
  The `Retry-After` branch is now capped by the same attempt budget as the
  exponential-backoff branch; after `_MAX_RETRIES` attempts the request
  returns its last status, the import cycle completes, the guard is released
  and the failure surfaces as a repair issue (`datadis_quota_exhausted` for
  persistent 429s, `datadis_unreachable` for 5xx).
- **Non-atomic `energy_data.csv` writes (MAJOR-1, part 1)**: the file was
  truncated in place before writing, so a crash/power loss/OOM kill mid-write
  destroyed the entire ~2-year local history (not fully re-fetchable: Datadis
  caps retrieval at 2 years and CNMC refuses old files). Writes now go to
  `energy_data.csv.tmp`, are fsynced, and are moved into place with
  `os.replace()`.
- **Zero parse-error tolerance in `energy_data.csv` (MAJOR-1, part 2)**: a
  truncated final line or any corrupted row raised out of the import task and
  repeated on every cycle, silently importing nothing. Corrupted lines are now
  skipped with a warning (including a per-file summary count) and the import
  continues with the remaining history.
- **`esios_token_missing` repair issue was unreachable (MAJOR-3)**: nothing
  ever set `REE.last_error = "no_token"`, so the shipped `esios_token_missing`
  issue could never appear in the Repairs UI (the 1.1.0-fork CHANGELOG claim
  about "missing" ESIOS tokens becoming repair issues only becomes true with
  this release). `set_config()` now sets the signal when no ESIOS token is
  configured and clears it when one exists.
- **Statistics rebuild stalled the event loop (MAJOR-5)**: the ~17,000-
  iteration (2 years hourly) `create_statistics()` loop ran synchronously on
  the event loop, stalling it ~100–400 ms per rebuild. It touches no async HA
  APIs, so all three call sites (full rebuild and incremental resume in the
  import cycle, plus the reprocess service) now run it via
  `hass.async_add_executor_job`.

### Added
- Regression tests for the four fixes: bounded retries with `Retry-After`
  (request + login, 429 and 5xx), atomic-write crash simulation, corrupted/
  truncated/blank-line CSV parsing, the `no_token` repair wiring, and
  executor-routing of the statistics rebuild
  (`tests/test_retry_bounded.py`, `tests/test_csv_robustness.py`,
  `tests/test_esios_token_missing.py`, `tests/test_statistics_off_loop.py`,
  plus `tests/test_fixes_offline.py`, a stdlib-unittest variant runnable
  without homeassistant installed).

[1.2.0-fork]: https://github.com/pisolutions-es/enchufado/releases/tag/v1.2.0-fork
[1.1.1-fork]: https://github.com/pisolutions-es/enchufado/releases/tag/v1.1.1-fork
[1.1.0-fork]: https://github.com/pisolutions-es/enchufado/releases/tag/v1.1.0-fork
[1.0.0-fork]: https://github.com/pisolutions-es/enchufado/releases/tag/v1.0.0-fork

## [1.1.0-fork] — 2026-09-18

Hardening release from the v1.1.0 audit: calendar correctness, import
lifecycle, response validation and user-visible API health. No entity IDs,
statistic IDs or config-entry data were changed: existing installations
upgrade in place with no user action.

### Added
- **HA Repairs UI integration**: upstream API failures are no longer silent
  debug-log noise. Datadis errors (auth rejected, daily quota exhausted,
  unreachable) and REE/ESIOS errors (token rejected, missing, unreachable)
  now surface as repair issues under Settings → Repairs, with Spanish and
  English strings. Issues auto-clear when the client recovers on the next
  import cycle and are cleaned up on integration unload, so no stale entries
  linger after a reload.
- Test suite grew to 72 tests (from 49): response-validation tests for all
  three clients, Madrid-calendar tests, repair-issue lifecycle tests and
  import-coalescing / cancellation tests.

### Fixed
- **Timezone-correct calendar dates**: `date.today()` resolves in the *host*
  timezone, so on UTC-configured installs (Docker/NAS/cloud) the daily
  import window and the current-month billing boundary shifted by a day for
  the last hours of each Madrid day. All calendar logic now uses an explicit
  `madrid_today()` (Europe/Madrid).
- **Overlapping import triggers are coalesced**: a second trigger (service
  call, scheduled run, setup) while an import is already running no longer
  stacks a duplicate import chain that doubled Datadis/REE API calls and
  raced on the CSV/statistics writes. The in-flight guard resets in a
  done-callback, so a failed import cannot wedge it.
- **No leaked scheduled imports**: the 0–3600 s jitter sleep of the 06:30
  scheduled import is now a task tracked by the config entry, so an
  unload/reload before the jitter elapses cancels it instead of leaking a
  sleeping task that would later import against a torn-down hass.
- **Clients validate responses instead of trusting them**:
  - Datadis login: an HTML/empty 200 body is no longer stored as the auth
    token, and a 200 with a non-JSON body (WAF page) fails fast instead of
    burning three retries of the daily quota.
  - Datadis supplies/contract/timeCurve: dict-instead-of-list payloads,
    non-dict items and NaN/bool/negative kWh records are skipped with a log
    instead of raising deep inside the import task.
  - REE/ESIOS: a missing `indicator.values` or a non-JSON 200 is now a hard
    failure that stops the chunk loop; malformed per-value entries are
    skipped and NaN prices dropped.
  - CNMC: the bill GET status is checked, and non-dict/JSON payloads or
    incomplete `gasto` blocks leave the period unpriced instead of raising
    `KeyError`.

### Notes for users of the fork
- If Datadis or REE goes down, look for an Enchufado card in Settings →
  Repairs; it disappears automatically once the API recovers.
- Behaviour of service calls (`import_energy_data`,
  `force_import_energy_data`, `reprocess_energy_data`), entities, statistics
  and stored CSV files is unchanged from 1.0.0-fork.

## [1.0.0-fork] — 2026-09-17

Quality and resilience release for the pisolutions-es fork. No entity IDs,
statistic IDs or config-entry data were changed: existing installations
upgrade in place with no user action.

### Added
- Test suite (`tests/`, 49 tests, pytest + pytest-homeassistant-custom-component)
  covering the coordinator (energy CSV persistence incl. legacy format, hourly
  statistics, billing-period CSV, monthly period generation), the Datadis
  client (token reuse, 401 refresh, curve parsing, malformed records),
  the REE price client, the CNMC bill simulator (upload/bill flow, warning
  paths, data-range guards), the config flow (full two-step flow, error
  forms, contract fallback) and the entry lifecycle (setup/unload roundtrip,
  migration guard, number entity).
- `async_migrate_entry` with an explicit `ConfigFlow.VERSION = 1`; config
  entries from a newer version (downgrade scenario) are now refused with a
  clear error instead of loading half-migrated.
- `CHANGELOG.md`.

### Fixed / improved
- **Datadis client resilience**: shared `aiohttp` session with explicit
  timeouts (60 s total / 15 s connect) instead of one un-timed session per
  request; bounded exponential backoff with jitter on connection errors,
  429 and 5xx; `Retry-After` honored (clamped to 1 s–1 h); a repeated 429
  without `Retry-After` is treated as the daily quota being exhausted and
  short-circuits further requests until next midnight (peninsular Spain)
  instead of burning the quota with retries. The shared session is closed
  on entry unload.
- **Timeouts everywhere**: REE/ESIOS and CNMC requests now have explicit
  client timeouts; a REE non-200 response is logged instead of failing
  silently.
- **No write amplification**: `enchufado.current_bill` is only rewritten
  when its state or attributes actually change, so idle cycles no longer
  add recorder event rows. Regression tests pin the caching contract: an
  up-to-date import cycle makes zero Datadis calls, never rewrites
  `energy_data.csv`, and re-inserts no consumption/cost statistics; chunked
  price fetching only requests the missing tail after the cached horizon.
- **Config flow isolation**: supplies list, login token and form data moved
  from class attributes to instance attributes so concurrent flows cannot
  leak each other's state.
- **CancelledError** is re-raised in client retry loops so HA reloads/shutdown
  are never swallowed.
- Coordinator type hints and docstrings; dead imports removed; class-level
  attribute defaults cleaned up (no functional change).

### Notes for users of the fork
- Behaviour of service calls (`import_energy_data`,
  `force_import_energy_data`, `reprocess_energy_data`), entities, statistics
  and stored CSV files is unchanged.
- If Datadis keeps answering "too many requests", the integration now waits
  until the quota resets instead of hammering the API; check the logs for the
  "daily quota" warning.
