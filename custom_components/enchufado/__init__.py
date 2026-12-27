"""Enchufado — PVPC energy statistics via Datadis."""
import asyncio
import logging
import os
from os import makedirs
from os.path import exists
from random import randint

from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import Platform
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.event import async_track_time_change

from .const import (
    BILLING_PERIODS_FILENAME,
    CURRENT_BILL_STATE,
    DOMAIN,
    ENERGY_FILENAME,
)
from .coordinator import EnchufadoCoordinator, _QUOTA_STATE_FILENAME
from .datadis import Datadis
from .repairs import async_clear_repairs

_LOGGER = logging.getLogger(__name__)

PLATFORMS = [Platform.NUMBER, Platform.SENSOR, Platform.BUTTON]


async def async_setup_entry(hass, entry) -> bool:
    _LOGGER.debug("async_setup_entry: entry_id=%s", entry.entry_id)
    # Delete legacy unsuffixed repair issues from previous versions once.
    for legacy_key in (f"{DOMAIN}_datadis_unavailable", f"{DOMAIN}_esios_unavailable"):
        ir.async_delete_issue(hass, DOMAIN, legacy_key)

    # The options flow stores re-entered credentials/token in entry.options,
    # while the initial config lives in entry.data. Merging both (options win)
    # is what makes "Configure" take effect: reading entry.data alone silently
    # kept the old credentials after a reload.
    hass_data = {**entry.data, **entry.options}
    coordinator = EnchufadoCoordinator(hass, entry, hass_data)
    entry.runtime_data = coordinator

    await hass.async_add_executor_job(
        _prepare_data_dir,
        hass.config.path(DOMAIN),
        coordinator.user_files_path,
        coordinator.datadis,
        coordinator,
    )

    entry.async_on_unload(entry.add_update_listener(options_update_listener))

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)

    _setup_services(hass)
    _import_task(entry)
    _live_pvpc_task(entry)
    return True


def _prepare_data_dir(
    base_path: str,
    data_path: str,
    datadis: Datadis,
    coordinator: EnchufadoCoordinator | None = None,
) -> None:
    """Create this entry's data directory and adopt the pre-refactor files.

    Blocking on purpose: callers run it in the executor. Before the per-entry
    refactor every config entry shared ``<config>/enchufado``, so two supply
    points appended to the same CSV and shared one quota window. The legacy
    files are moved into the first entry's directory (``os.replace``, same
    filesystem), which keeps the stored history across the upgrade.

    The quota window is restored here too: this runs in the executor, so the
    file read stays off the event loop (HA's blocking-call detector flags
    open() on the loop) and only after the directory exists.
    """
    if not exists(base_path):
        makedirs(base_path)
    if not exists(data_path):
        makedirs(data_path)
    if data_path != base_path:
        for name in (ENERGY_FILENAME, BILLING_PERIODS_FILENAME, _QUOTA_STATE_FILENAME):
            legacy = os.path.join(base_path, name)
            target = os.path.join(data_path, name)
            if exists(legacy) and not exists(target):
                try:
                    os.replace(legacy, target)
                except OSError as err:
                    # Best effort: a permission error must not abort entry
                    # setup. The legacy file stays in place and the entry
                    # starts with a fresh history instead.
                    _LOGGER.warning(
                        "Enchufado: could not adopt legacy data file %s: %s", name, err
                    )
                else:
                    _LOGGER.info("Enchufado: adopted legacy data file %s", name)
    datadis.load_quota_state()
    if coordinator is not None:
        coordinator.load_local_snapshots()


def _live_pvpc_task(entry, force: bool = False) -> None:
    """Refresh live today/tomorrow PVPC prices in the background (0 Datadis calls)."""
    coordinator: EnchufadoCoordinator | None = getattr(entry, "runtime_data", None)
    if coordinator is None or getattr(coordinator, "_shutdown", False):
        return
    if not coordinator.esios_token:
        return

    async def _run() -> None:
        await coordinator.async_refresh_live_prices(force=force)

    def _on_done(task) -> None:
        if not task.cancelled():
            exc = task.exception()
            if exc is not None:
                _LOGGER.debug("Enchufado live PVPC refresh failed: %s", exc)

    task = entry.async_create_task(coordinator.hass, _run(), "enchufado live pvpc")
    task.add_done_callback(_on_done)


def _import_task(entry, force: bool = False) -> None:
    """Start an import unless one is already running for this entry.

    The flag lives on the coordinator so concurrent triggers (scheduled, service,
    setup) no longer stack duplicate import chains that double API calls and
    race on the CSV/statistics writes. The reset runs in a done-callback so a
    raised import error cannot leave the flag stuck.
    """
    coordinator: EnchufadoCoordinator | None = getattr(entry, "runtime_data", None)
    if coordinator is None or getattr(coordinator, "_shutdown", False):
        return
    if coordinator.import_running:
        if force:
            # A user-triggered force import must not be silently dropped
            # because the scheduled one is still running: queue it and let
            # the done-callback start it.
            coordinator.pending_force = True
            _LOGGER.debug("import already running — queueing the forced import")
        else:
            _LOGGER.debug("import already running, skipping overlapping trigger")
        return
    coordinator.import_running = True

    async def _run() -> None:
        await coordinator.import_energy_data(force)

    def _on_done(task) -> None:
        coordinator.import_running = False
        if not task.cancelled():
            exc = task.exception()
            if exc is not None:
                _LOGGER.error("Enchufado import failed: %s", exc, exc_info=exc)
        if coordinator.pending_force:
            coordinator.pending_force = False
            _import_task(entry, force=True)

    task = entry.async_create_task(coordinator.hass, _run(), "enchufado import")
    task.add_done_callback(_on_done)


def _loaded_entries(hass):
    return [
        entry
        for entry in hass.config_entries.async_entries(DOMAIN)
        if entry.state == ConfigEntryState.LOADED
    ]


def _setup_services(hass) -> None:
    if hass.services.has_service(DOMAIN, "import_energy_data"):
        return

    async def _handle_import(call):
        for entry in _loaded_entries(hass):
            _import_task(entry)

    async def _handle_force_import(call):
        for entry in _loaded_entries(hass):
            _import_task(entry, force=True)

    async def _handle_reprocess(call):
        # reprocess re-reads the CSV and re-publishes statistics: running it
        # while an import is writing the file would read a half-updated
        # history and race on the recorder.
        for entry in _loaded_entries(hass):
            coordinator: EnchufadoCoordinator | None = getattr(entry, "runtime_data", None)
            if coordinator is None:
                continue
            if coordinator.import_running:
                _LOGGER.warning(
                    "reprocess_energy_data ignored: an import is already running, try again later"
                )
                continue
            coordinator.import_running = True

            def _clear_running(task, coord=coordinator) -> None:
                coord.import_running = False
                if not task.cancelled():
                    exc = task.exception()
                    if exc is not None:
                        _LOGGER.error(
                            "Enchufado reprocess failed: %s", exc, exc_info=exc
                        )

            task = entry.async_create_task(
                hass, coordinator.reprocess_energy_data(), "enchufado reprocess"
            )
            task.add_done_callback(_clear_running)

    async def _delayed_import(entry) -> None:
        await asyncio.sleep(randint(0, 3600))
        _import_task(entry)

    async def _handle_scheduled_import(now):
        # The sleep is a task tracked by the entry so an unload/reload before
        # the jitter elapses cancels it instead of leaking a timer + import.
        for entry in _loaded_entries(hass):
            entry.async_create_task(hass, _delayed_import(entry), "enchufado scheduled import")

    async def _handle_live_pvpc_schedule(now):
        for entry in _loaded_entries(hass):
            _live_pvpc_task(entry)

    async def _handle_hourly_tick(now):
        for entry in _loaded_entries(hass):
            coordinator: EnchufadoCoordinator | None = getattr(entry, "runtime_data", None)
            if coordinator is not None and not getattr(coordinator, "_shutdown", False):
                coordinator.notify_listeners()

    hass.services.async_register(DOMAIN, "import_energy_data", _handle_import)
    hass.services.async_register(DOMAIN, "force_import_energy_data", _handle_force_import)
    hass.services.async_register(DOMAIN, "reprocess_energy_data", _handle_reprocess)
    unsub_tracker = async_track_time_change(
        hass, _handle_scheduled_import, hour=6, minute=30, second=0
    )
    unsub_pvpc_2020 = async_track_time_change(
        hass, _handle_live_pvpc_schedule, hour=20, minute=20, second=0
    )
    unsub_pvpc_2045 = async_track_time_change(
        hass, _handle_live_pvpc_schedule, hour=20, minute=45, second=0
    )
    unsub_hourly = async_track_time_change(
        hass, _handle_hourly_tick, minute=0, second=5
    )
    domain_data = hass.data.setdefault(DOMAIN, {})
    domain_data["unsub_tracker"] = unsub_tracker
    domain_data["unsub_extra_trackers"] = [unsub_pvpc_2020, unsub_pvpc_2045, unsub_hourly]


async def options_update_listener(hass, config_entry):
    await hass.config_entries.async_reload(config_entry.entry_id)


async def async_migrate_entry(hass, config_entry) -> bool:
    """Migrate a config entry to the current schema version.

    The data schema has been stable since the first release (version 1), so
    there is nothing to rewrite; entries from older fork builds load as-is.
    Entries from a NEWER version (downgrade) are refused rather than loaded
    half-migrated.
    """
    if config_entry.version > 1:
        _LOGGER.error(
            "Enchufado config entry version %s is newer than this integration "
            "supports — update the Enchufado integration",
            config_entry.version,
        )
        return False
    return True


async def async_unload_entry(hass, entry) -> bool:
    unloaded = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unloaded:
        coordinator: EnchufadoCoordinator | None = getattr(entry, "runtime_data", None)
        if coordinator is not None:
            await coordinator.async_shutdown()
        await async_clear_repairs(hass, entry)

        other_loaded = [
            e
            for e in hass.config_entries.async_entries(DOMAIN)
            if e.entry_id != entry.entry_id and e.state == ConfigEntryState.LOADED
        ]
        if not other_loaded:
            unsub_tracker = hass.data.get(DOMAIN, {}).pop("unsub_tracker", None)
            if unsub_tracker is not None:
                unsub_tracker()
            for unsub in hass.data.get(DOMAIN, {}).pop("unsub_extra_trackers", []):
                unsub()
            if DOMAIN in hass.data and not hass.data[DOMAIN]:
                hass.data.pop(DOMAIN, None)
            # The summary state is injected with hass.states.async_set (no entity
            # registry entry), so nothing else removes it: without this it lingers
            # as a ghost state after the integration is removed or disabled.
            hass.states.async_remove(CURRENT_BILL_STATE)
            hass.services.async_remove(DOMAIN, "import_energy_data")
            hass.services.async_remove(DOMAIN, "force_import_energy_data")
            hass.services.async_remove(DOMAIN, "reprocess_energy_data")
    return unloaded
