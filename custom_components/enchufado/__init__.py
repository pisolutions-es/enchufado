"""Enchufado — PVPC energy statistics via Datadis."""
import asyncio
import logging
from os import makedirs
from os.path import exists
from random import randint

from homeassistant.const import Platform
from homeassistant.helpers.event import async_track_time_change

from .cnmc import close_session as close_cnmc_session
from .const import CURRENT_BILL_STATE, DOMAIN
from .coordinator import EnchufadoCoordinator
from .datadis import Datadis, close_session as close_datadis_session
from .ree import close_session as close_ree_session
from .repairs import async_clear_repairs

_LOGGER = logging.getLogger(__name__)

PLATFORMS = [Platform.NUMBER]


async def async_setup_entry(hass, entry) -> bool:
    _LOGGER.debug("async_setup_entry: entry_id=%s", entry.entry_id)
    # The options flow stores re-entered credentials/token in entry.options,
    # while the initial config lives in entry.data. Merging both (options win)
    # is what makes "Configure" take effect: reading entry.data alone silently
    # kept the old credentials after a reload.
    hass_data = {**entry.data, **entry.options}
    EnchufadoCoordinator.set_config(hass_data, hass)

    await hass.async_add_executor_job(_ensure_data_dir)

    unsub = entry.add_update_listener(options_update_listener)
    hass_data["unsub_options_update_listener"] = unsub
    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = hass_data

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)

    _setup_services(hass, entry)
    _import_task(hass, entry)
    return True


def _ensure_data_dir():
    if not exists(EnchufadoCoordinator.user_files_path):
        makedirs(EnchufadoCoordinator.user_files_path)
    # Restore the persisted quota window here: this runs in the executor, so
    # the file read stays off the event loop (HA's blocking-call detector
    # flags open() on the loop) and only after the directory exists.
    Datadis.load_quota_state()


def _import_task(hass, entry, force: bool = False) -> None:
    """Start an import unless one is already running for this entry.

    The flag lives in entry data so concurrent triggers (scheduled, service,
    setup) no longer stack duplicate import chains that double API calls and
    race on the CSV/statistics writes. The reset runs in a done-callback so a
    raised import error cannot leave the flag stuck.
    """
    data = hass.data.get(DOMAIN, {}).get(entry.entry_id)
    if data is None:
        return
    if data.get("import_running"):
        if force:
            # A user-triggered force import must not be silently dropped
            # because the scheduled one is still running: queue it and let
            # the done-callback start it.
            data["pending_force"] = True
            _LOGGER.debug("import already running — queueing the forced import")
        else:
            _LOGGER.debug("import already running, skipping overlapping trigger")
        return
    data["import_running"] = True

    async def _run() -> None:
        await EnchufadoCoordinator.import_energy_data(hass, force)

    def _on_done(_task) -> None:
        data.pop("import_running", None)
        if data.pop("pending_force", None):
            _import_task(hass, entry, force=True)

    task = entry.async_create_task(hass, _run(), "enchufado import")
    task.add_done_callback(_on_done)


def _setup_services(hass, entry) -> None:
    async def _handle_import(call):
        _import_task(hass, entry)

    async def _handle_force_import(call):
        _import_task(hass, entry, force=True)

    async def _handle_reprocess(call):
        # reprocess re-reads the CSV and re-publishes statistics: running it
        # while an import is writing the file would read a half-updated
        # history and race on the recorder.
        data = hass.data.get(DOMAIN, {}).get(entry.entry_id)
        if data is None:
            return
        if data.get("import_running"):
            _LOGGER.warning(
                "reprocess_energy_data ignored: an import is already running, try again later"
            )
            return
        data["import_running"] = True
        task = entry.async_create_task(
            hass, EnchufadoCoordinator.reprocess_energy_data(hass), "enchufado reprocess"
        )
        task.add_done_callback(lambda _: data.pop("import_running", None))

    async def _handle_scheduled_import(now):
        # The sleep is a task tracked by the entry so an unload/reload before
        # the jitter elapses cancels it instead of leaking a timer + import.
        entry.async_create_task(hass, _delayed_import(), "enchufado scheduled import")

    async def _delayed_import() -> None:
        await asyncio.sleep(randint(0, 3600))
        _import_task(hass, entry)

    hass.services.async_register(DOMAIN, "import_energy_data", _handle_import)
    hass.services.async_register(DOMAIN, "force_import_energy_data", _handle_force_import)
    hass.services.async_register(DOMAIN, "reprocess_energy_data", _handle_reprocess)
    unsub_tracker = async_track_time_change(hass, _handle_scheduled_import, hour=6, minute=30, second=0)
    entry.async_on_unload(unsub_tracker)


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
        entry_data = hass.data[DOMAIN].pop(entry.entry_id)
        entry_data["unsub_options_update_listener"]()
        await close_datadis_session()
        await close_ree_session()
        await close_cnmc_session()
        await async_clear_repairs(hass)
        # The summary state is injected with hass.states.async_set (no entity
        # registry entry), so nothing else removes it: without this it lingers
        # as a ghost state after the integration is removed or disabled.
        hass.states.async_remove(CURRENT_BILL_STATE)
        hass.services.async_remove(DOMAIN, "import_energy_data")
        hass.services.async_remove(DOMAIN, "force_import_energy_data")
        hass.services.async_remove(DOMAIN, "reprocess_energy_data")
    return unloaded


