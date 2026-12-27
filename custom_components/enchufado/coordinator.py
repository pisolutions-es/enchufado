"""Coordinator for Enchufado integration.

Statistics handling and data persistence derived from pvpc_energy by yinyang17
(https://github.com/yinyang17/pvpc_energy), used under MIT licence.
"""
import asyncio
import datetime
import json
import logging
import os
import tempfile
from os.path import exists
from typing import Any, Awaitable, Callable

import aiohttp
from homeassistant.components.recorder import get_instance
from homeassistant.components.recorder.models import StatisticData, StatisticMeanType, StatisticMetaData
from homeassistant.components.recorder.statistics import (
    async_add_external_statistics,
    get_last_statistics,
    statistics_during_period,
)
from homeassistant.const import CURRENCY_EURO, UnitOfEnergy
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.aiohttp_client import async_create_clientsession
from homeassistant.util.unit_conversion import EnergyConverter

from .cnmc import calculate_bill
from .const import (
    BILLING_PERIODS_FILENAME,
    BILL_STATISTIC_ID,
    BILL_STATISTIC_NAME,
    CONF_AUTHORIZED_NIF,
    CONF_CUPS,
    CONF_DATADIS_PASSWORD,
    CONF_DATADIS_USER,
    CONF_DISTRIBUTOR_CODE,
    CONF_ESIOS_TOKEN,
    CONF_POINT_TYPE,
    CONF_POWER_HIGH,
    CONF_POWER_LOW,
    CONF_ZIP_CODE,
    CONSUMPTION_STATISTIC_ID,
    CONSUMPTION_STATISTIC_NAME,
    COST_STATISTIC_ID,
    COST_STATISTIC_NAME,
    CURRENT_BILL_STATE,
    DOMAIN,
    ENERGY_FILENAME,
    LIVE_PVPC_CACHE_FILENAME,
)
from .datadis import Datadis
from .ree import REE
from .repairs import async_manage_repairs
from .util import MADRID_TZ, madrid_day_hours, madrid_timestamp, madrid_today

_LOGGER = logging.getLogger(__name__)

_CLIENT_TIMEOUT = aiohttp.ClientTimeout(total=60, connect=15)

_QUOTA_STATE_FILENAME = "datadis_quota_state.json"


def data_dir_for_entry(hass: HomeAssistant, entry) -> str:
    """Return the data directory owned by this config entry.

    Before the per-entry refactor every entry shared ``<config>/enchufado``,
    so two supply points wrote the same CSV and the same quota window. Each
    entry now gets its own subdirectory; ``__init__.async_setup_entry`` moves
    the legacy files into it once (see ``_prepare_data_dir``). Tests build
    coordinators without an entry and keep using the legacy path.
    """
    base = hass.config.path(DOMAIN)
    if entry is None:
        return base
    return os.path.join(base, entry.entry_id)


class EnchufadoCoordinator:
    consumption_metadata = StatisticMetaData(
        name=CONSUMPTION_STATISTIC_NAME,
        mean_type=StatisticMeanType.NONE,
        unit_class=EnergyConverter.UNIT_CLASS,
        has_sum=True,
        source=DOMAIN,
        statistic_id=CONSUMPTION_STATISTIC_ID,
        unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
    )
    cost_metadata = StatisticMetaData(
        name=COST_STATISTIC_NAME,
        mean_type=StatisticMeanType.NONE,
        unit_class=None,
        has_sum=True,
        source=DOMAIN,
        statistic_id=COST_STATISTIC_ID,
        unit_of_measurement=CURRENCY_EURO,
    )
    bill_metadata = StatisticMetaData(
        name=BILL_STATISTIC_NAME,
        mean_type=StatisticMeanType.NONE,
        unit_class=None,
        has_sum=True,
        source=DOMAIN,
        statistic_id=BILL_STATISTIC_ID,
        unit_of_measurement=CURRENCY_EURO,
    )

    _SENSITIVE_CONFIG_KEYS = frozenset({
        CONF_DATADIS_USER,
        CONF_DATADIS_PASSWORD,
        CONF_AUTHORIZED_NIF,
        CONF_ESIOS_TOKEN,
        CONF_CUPS,
        CONF_ZIP_CODE,
    })

    def __init__(
        self,
        hass: HomeAssistant,
        entry: Any,
        config: dict[str, Any],
        session: aiohttp.ClientSession | None = None,
    ) -> None:
        """Apply config-entry data and initialize the Datadis and REE clients."""
        _LOGGER.debug(
            "coordinator init: %s",
            {k: v for k, v in config.items() if k not in EnchufadoCoordinator._SENSITIVE_CONFIG_KEYS},
        )
        self.hass = hass
        self.entry = entry
        self.config = config
        self.datadis_user: str | None = config.get(CONF_DATADIS_USER)
        self.datadis_password: str | None = config.get(CONF_DATADIS_PASSWORD)
        self.cups: str | None = config.get(CONF_CUPS)
        self.authorized_nif: str | None = config.get(CONF_AUTHORIZED_NIF)
        self.power_high: float = config.get(CONF_POWER_HIGH, 4.6)
        self.power_low: float = config.get(CONF_POWER_LOW, 4.6)
        self.zip_code: str = config.get(CONF_ZIP_CODE, "")
        self.esios_token: str | None = config.get(CONF_ESIOS_TOKEN)

        self.user_files_path: str = data_dir_for_entry(hass, entry)
        self.energy_file: str = f"{self.user_files_path}/{ENERGY_FILENAME}"
        self.billing_periods_file: str = f"{self.user_files_path}/{BILLING_PERIODS_FILENAME}"
        self.live_pvpc_cache_file: str = f"{self.user_files_path}/{LIVE_PVPC_CACHE_FILENAME}"
        # True once enchufado:bill has been published in this process; avoids
        # re-inserting the whole bill history on every import cycle.
        self.bill_stats_published: bool = False
        self.import_running: bool = False
        self.pending_force: bool = False
        self._reauth_started: bool = False
        self._shutdown: bool = False
        self._listeners: list[Callable[[], None]] = []
        self._live_pvpc_lock: asyncio.Lock = asyncio.Lock()
        self.live_prices: dict[int, float] = {}
        self.latest_consumptions: dict[int, dict[str, Any]] = {}
        self.latest_prices: dict[int, float] = {}
        self.latest_bills: list[dict[str, Any]] = []

        self.session: aiohttp.ClientSession = (
            session
            if session is not None
            else async_create_clientsession(
                hass,
                timeout=_CLIENT_TIMEOUT,
                cookie_jar=aiohttp.CookieJar(unsafe=True),
            )
        )
        self.datadis = Datadis(
            hass,
            self.user_files_path,
            username=self.datadis_user,
            password=self.datadis_password,
            cups=self.cups,
            distributor_code=config[CONF_DISTRIBUTOR_CODE],
            point_type=config[CONF_POINT_TYPE],
            authorized_nif=self.authorized_nif,
            session=self.session,
        )
        self.ree = REE(hass, token=self.esios_token, session=self.session)
        if not self.esios_token:
            # Health signal for the Repairs UI (esios_token_missing): without
            # it the issue could never appear, since the REE client is only
            # invoked when a token exists and only sets "auth"/"network".
            self.ree.last_error = "no_token"
            _LOGGER.warning(
                "No ESIOS API token configured — PVPC prices won't update. "
                "Open the integration's Configure dialog to set one."
            )
        else:
            self.ree.last_error = None

    async def async_shutdown(self) -> None:
        """Close the shared client session on entry unload."""
        self._shutdown = True
        if self.session is not None and not getattr(self.session, "closed", False):
            await self.session.close()

    def add_listener(self, update_callback: Callable[[], None]) -> Callable[[], None]:
        """Register a listener called whenever coordinator snapshots change."""
        self._listeners.append(update_callback)

        def _remove() -> None:
            if update_callback in self._listeners:
                self._listeners.remove(update_callback)

        return _remove

    def notify_listeners(self) -> None:
        """Notify all registered entity listeners."""
        for cb in list(self._listeners):
            try:
                cb()
            except Exception as err:
                _LOGGER.debug("Enchufado listener callback error: %s", err)

    def load_local_snapshots(self) -> None:
        """Blocking: load local CSVs and live PVPC cache on startup (0 API calls)."""
        if not self.user_files_path:
            return
        try:
            consumptions, prices = self._read_energy_file(self.energy_file)
            if consumptions:
                self.latest_consumptions = consumptions
            if prices:
                self.latest_prices = prices
        except OSError as err:
            _LOGGER.debug("Could not preload energy_data.csv: %s", err)
        try:
            bills = self.load_billing_periods(self.billing_periods_file)
            if bills:
                self.latest_bills = bills
        except OSError as err:
            _LOGGER.debug("Could not preload billing_periods.csv: %s", err)
        self._load_live_pvpc_cache()

    def _load_live_pvpc_cache(self) -> None:
        """Blocking: restore cached today/tomorrow PVPC prices from disk."""
        if not self.live_pvpc_cache_file or not exists(self.live_pvpc_cache_file):
            return
        try:
            with open(self.live_pvpc_cache_file, encoding="utf-8") as fh:
                raw = json.load(fh)
            if isinstance(raw, dict):
                today = madrid_today()
                cutoff = madrid_timestamp(today - datetime.timedelta(days=1))
                self.live_prices = {
                    int(k): float(v)
                    for k, v in raw.items()
                    if int(k) >= cutoff
                }
        except (OSError, ValueError, TypeError) as err:
            _LOGGER.debug("Could not load live PVPC cache: %s", err)

    def _save_live_pvpc_cache(self) -> None:
        """Blocking: atomically save today/tomorrow PVPC prices to disk."""
        if not self.user_files_path:
            return
        os.makedirs(self.user_files_path, exist_ok=True)
        today = madrid_today()
        cutoff = madrid_timestamp(today - datetime.timedelta(days=1))
        pruned = {
            str(k): v for k, v in self.live_prices.items() if k >= cutoff
        }
        tmp = None
        try:
            with tempfile.NamedTemporaryFile(
                "w",
                encoding="utf-8",
                dir=self.user_files_path,
                prefix=".pvpc_live_cache.",
                suffix=".tmp",
                delete=False,
            ) as fh:
                tmp = fh.name
                json.dump(pruned, fh)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp, self.live_pvpc_cache_file)
        except OSError as err:
            if tmp and exists(tmp):
                try:
                    os.unlink(tmp)
                except OSError:
                    pass
            _LOGGER.debug("Could not persist live PVPC cache: %s", err)

    async def async_refresh_live_prices(self, force: bool = False) -> bool:
        """Fetch today (and tomorrow after 20:15 Madrid) PVPC prices via ESIOS/REE.

        Never touches Datadis. Uses disk cache so restarts burn zero ESIOS calls.
        """
        if not self.esios_token or self._shutdown:
            return False
        async with self._live_pvpc_lock:
            now_local = datetime.datetime.now(MADRID_TZ)
            today = now_local.date()
            tomorrow = today + datetime.timedelta(days=1)

            if not self.live_prices:
                await self.hass.async_add_executor_job(self._load_live_pvpc_cache)

            today_hours = sum(
                1
                for ts in self.live_prices
                if datetime.datetime.fromtimestamp(ts, MADRID_TZ).date() == today
            )
            tomorrow_hours = sum(
                1
                for ts in self.live_prices
                if datetime.datetime.fromtimestamp(ts, MADRID_TZ).date() == tomorrow
            )
            after_publish = (now_local.hour, now_local.minute) >= (20, 15)
            need_today = today_hours < 23
            need_tomorrow = after_publish and tomorrow_hours < 23

            if not force and not need_today and not need_tomorrow:
                return False

            end_req = tomorrow if (after_publish or force) else today
            fetched = await self.ree.pvpc(today, end_req)
            if not fetched:
                return False

            self.live_prices.update(fetched)
            await self.hass.async_add_executor_job(self._save_live_pvpc_cache)
            self.notify_listeners()
            return True

    async def reprocess_energy_data(self) -> None:
        """Rebuild consumption/cost statistics from the locally stored data."""
        _LOGGER.debug("reprocess_energy_data()")
        consumptions, prices = await self.load_energy_data(
            self.hass, self.energy_file
        )
        if consumptions:
            # CPU-bound (~17k iterations for 2 years of hourly data): keep it
            # off the event loop, like all the other file/recorder work.
            c_stats, cost_stats = await self.hass.async_add_executor_job(
                self.create_statistics, 0, consumptions, prices, 0, 0
            )
            async_add_external_statistics(self.hass, self.consumption_metadata, c_stats)
            async_add_external_statistics(self.hass, self.cost_metadata, cost_stats)

    async def import_energy_data(self, force_update: bool = False) -> None:
        """Pull missing consumption (Datadis) and prices (REE), refresh stats and bills.

        With force_update=True the full ~2-year window is refetched and
        statistics are rebuilt from scratch.
        """
        _LOGGER.debug("import_energy_data(force_update=%s)", force_update)
        energy_file_exists = await self.hass.async_add_executor_job(exists, self.energy_file)
        _LOGGER.debug("energy_data path: %s (exists=%s)", self.energy_file, energy_file_exists)

        # Datadis rejects months whose 1st day exceeds the 2-year window.
        # Advancing by 1 month keeps us safely within the limit.
        _today = madrid_today()
        if _today.month == 12:
            start_date = datetime.date(_today.year - 1, 1, 1)
        else:
            start_date = datetime.date(_today.year - 2, _today.month + 1, 1)
        end_date = madrid_today() - datetime.timedelta(days=2)

        consumptions, prices = await self.load_energy_data(
            self.hass, self.energy_file, start_date
        )
        consumptions_len = len(consumptions)
        prices_len = len(prices)

        first_consumption_date = None
        last_consumption_date = None
        if consumptions:
            first_consumption_date = datetime.datetime.fromtimestamp(min(consumptions.keys()), MADRID_TZ).date()
            last_consumption_date = datetime.datetime.fromtimestamp(max(consumptions.keys()), MADRID_TZ).date()

        # --- Fetch consumption from Datadis ---
        datadis_start = start_date
        if not force_update and last_consumption_date and last_consumption_date >= start_date:
            if end_date <= last_consumption_date:
                datadis_start = None  # Already up to date
            else:
                datadis_start = last_consumption_date + datetime.timedelta(days=1)

        if force_update or datadis_start is not None:
            cooldown_fn = getattr(self.datadis, "cooldown_remaining", None)
            in_cooldown = (
                not force_update
                and bool(consumptions)
                and callable(cooldown_fn)
                and cooldown_fn() > 0
            )
            if in_cooldown:
                _LOGGER.info(
                    "Skipping Datadis fetch (cooldown active: %.0fs remaining)",
                    cooldown_fn(),
                )
            else:
                fetch_from = start_date if force_update else (datadis_start or start_date)
                _LOGGER.info("Fetching Datadis consumption: %s → %s", fetch_from, end_date)
                new_consumptions = await self.datadis.consumptions(fetch_from, end_date)
                if new_consumptions:
                    consumptions.update(new_consumptions)

        # --- Fetch PVPC prices from REE ---
        first_price_date = None
        last_price_date = None
        prev_price_keys = set(prices.keys())
        if prices:
            first_price_date = datetime.datetime.fromtimestamp(min(prices.keys()), MADRID_TZ).date()
            last_price_date = datetime.datetime.fromtimestamp(max(prices.keys()), MADRID_TZ).date()

        if self.esios_token:
            if force_update or first_price_date is None or first_price_date > start_date:
                await self.get_data(self.ree.pvpc, start_date, end_date, prices, 28, force_update)
            elif end_date > last_price_date:
                await self.get_data(
                    self.ree.pvpc, last_price_date + datetime.timedelta(days=1), end_date, prices, 28
                )

        # --- Save and update statistics if data changed ---
        new_price_keys = set(prices.keys()) - prev_price_keys
        if force_update or len(consumptions) > consumptions_len or len(prices) > prices_len:
            await self.save_energy_data(
                self.hass, self.energy_file, consumptions, prices
            )

            if consumptions:
                last_stat = await get_instance(self.hass).async_add_executor_job(
                    get_last_statistics, self.hass, 1, CONSUMPTION_STATISTIC_ID, True, set()
                )
                # get_last_statistics returns {} (or omits the id) when the
                # recorder has never seen these statistics; treat it as "no
                # resume point" instead of KeyErroring below.
                last_rows = (last_stat or {}).get(CONSUMPTION_STATISTIC_ID)
                # Prices that arrived late for hours already published with
                # price 0.0 must be re-priced: the resume path below only adds
                # rows AFTER the last recorded hour, so those cost rows would
                # otherwise stay at 0 € forever.
                backfilled_prices = (
                    bool(new_price_keys)
                    and bool(last_rows)
                    and min(new_price_keys) <= last_rows[0]["start"]
                )
                if (
                    force_update
                    or backfilled_prices
                    or not last_rows
                    or first_consumption_date is None
                    or first_consumption_date
                    != datetime.datetime.fromtimestamp(min(consumptions.keys()), MADRID_TZ).date()
                    or last_consumption_date
                    != datetime.datetime.fromtimestamp(last_rows[0]["start"], datetime.UTC).date()
                ):
                    # CPU-bound (~17k iterations for 2 years of hourly data):
                    # keep it off the event loop, like the file I/O above.
                    c_stats, cost_stats = await self.hass.async_add_executor_job(
                        self.create_statistics,
                        0,
                        consumptions,
                        prices,
                        0,
                        0,
                    )
                else:
                    start = datetime.datetime.fromtimestamp(last_rows[0]["start"], datetime.UTC)
                    stats = await get_instance(self.hass).async_add_executor_job(
                        statistics_during_period,
                        self.hass,
                        start,
                        None,
                        {CONSUMPTION_STATISTIC_ID, COST_STATISTIC_ID},
                        "hour",
                        None,
                        {"sum"},
                    )
                    cost_rows = stats.get(COST_STATISTIC_ID) or []
                    consumption_rows = stats.get(CONSUMPTION_STATISTIC_ID) or []
                    if not cost_rows or not consumption_rows:
                        # The CSV survived but the recorder statistics were
                        # wiped (DB migration, purge, new install): resume is
                        # impossible, rebuild the whole history. CPU-bound:
                        # keep it off the event loop.
                        _LOGGER.warning(
                            "Recorder returned no statistics for %s — rebuilding the full history",
                            COST_STATISTIC_ID,
                        )
                        c_stats, cost_stats = await self.hass.async_add_executor_job(
                            self.create_statistics,
                            0,
                            consumptions,
                            prices,
                            0,
                            0,
                        )
                    else:
                        total_consumption = consumption_rows[0]["sum"]
                        total_cost = cost_rows[0]["sum"]
                        last_ts = cost_rows[0]["start"]
                        c_stats, cost_stats = await self.hass.async_add_executor_job(
                            self.create_statistics,
                            last_ts,
                            consumptions,
                            prices,
                            total_consumption,
                            total_cost,
                        )

                _LOGGER.info(
                    "Inserting statistics: %d consumption, %d cost records",
                    len(c_stats),
                    len(cost_stats),
                )
                async_add_external_statistics(self.hass, self.consumption_metadata, c_stats)
                async_add_external_statistics(self.hass, self.cost_metadata, cost_stats)

        # --- Billing simulation via CNMC ---
        billing_periods = await self.get_billing_periods(consumptions)
        await self.calculate_bills(billing_periods, consumptions, force_update)

        self.latest_consumptions = consumptions
        self.latest_prices = prices
        self.latest_bills = billing_periods
        self.notify_listeners()

        # --- Repairs UI reflects the upstream health after this cycle ---
        # Tests build coordinators without a config entry; production always
        # has one, so skipping here never hides a real issue.
        if self.entry is not None:
            await async_manage_repairs(self.hass, self, self.entry)
            self._start_reauth_if_credentials_rejected()

        _LOGGER.debug("import_energy_data() done")

    @callback
    def _start_reauth_if_credentials_rejected(self) -> None:
        """Ask the user for new credentials when Datadis answered 401.

        A 401 means the stored password (or the authorized NIF) is no longer
        accepted, and no retry or repair issue can fix that by itself: only
        the user can supply a valid password. ``async_start_reauth`` is a
        callback and Home Assistant deduplicates a flow that is already
        running, so this is safe on every import cycle; the flag keeps the
        warning from repeating. The reload after a successful reauth builds
        a fresh coordinator, which clears the flag.
        """
        if self.datadis.last_error != "auth" or self._reauth_started:
            return
        self._reauth_started = True
        _LOGGER.warning(
            "Datadis rejected the stored credentials — requesting reauthentication"
        )
        self.entry.async_start_reauth(self.hass)

    @staticmethod
    async def get_data(
        getter: Callable[..., Awaitable[dict[int, float] | None]],
        start_date: datetime.date,
        end_date: datetime.date,
        data: dict[int, float],
        days: int,
        force_update: bool = False,
    ) -> None:
        """Fetch data in chunks, skipping already-cached date ranges.

        getter(start, end) returns {timestamp: value}, None on hard failure
        (stop), or {} for a legitimately empty range (continue).
        """
        data_len = len(data)
        request_start_date = end_date + datetime.timedelta(days=1)
        while request_start_date > start_date:
            request_end_date = request_start_date - datetime.timedelta(days=1)
            while (
                not force_update
                and madrid_timestamp(request_end_date) in data
                and request_end_date >= start_date
            ):
                request_end_date -= datetime.timedelta(days=1)
            if request_end_date < start_date:
                break
            request_start_date = request_end_date - datetime.timedelta(days=1)
            while (
                (force_update or madrid_timestamp(request_start_date) not in data)
                and request_start_date >= start_date
                and (request_end_date - request_start_date).days < days
            ):
                request_start_date -= datetime.timedelta(days=1)
            request_start_date += datetime.timedelta(days=1)
            new_data = await getter(request_start_date, request_end_date)
            if new_data is None:
                break
            if new_data:
                data.update(new_data)
        _LOGGER.debug("get_data: +%d new records", len(data) - data_len)

    @staticmethod
    def _read_energy_file(
        file_path: str, start_date: datetime.date | None = None
    ) -> tuple[dict[int, dict[str, Any]], dict[int, float]]:
        """Blocking: read + parse the energy CSV file. Call via executor."""
        consumptions = {}
        prices = {}
        if not exists(file_path):
            return consumptions, prices

        skipped = 0
        with open(file_path, "r") as f:
            has_reading_type = "reading_type" in f.readline()
            for line in f:
                try:
                    parts = line.rstrip("\n").split(",")
                    if has_reading_type:
                        timestamp, consumption, price, reading_type = parts[-4:]
                    else:
                        timestamp, consumption, price = parts[-3:]
                        reading_type = ""
                    timestamp = int(timestamp)
                    if consumption not in ("", "-"):
                        consumptions[timestamp] = {"value": float(consumption), "reading_type": reading_type}
                    if price not in ("", "-"):
                        prices[timestamp] = float(price)
                except (ValueError, IndexError) as exc:
                    # A truncated final line (crash mid-write of a pre-1.1.1
                    # file) or any corrupted row must not brick every future
                    # import: skip it and keep the rest of the history.
                    skipped += 1
                    _LOGGER.warning(
                        "Skipping corrupted line in %s: %r (%s)", file_path, line.strip()[:120], exc
                    )
        if skipped:
            _LOGGER.warning(
                "%s: skipped %d corrupted line(s); import continues with the remaining history",
                file_path,
                skipped,
            )

        if start_date and consumptions:
            timestamps = sorted(consumptions.keys())
            # Only drop incomplete days inside a 7-day recent grace window
            # relative to the latest day in the file. A permanently missing
            # hour from months ago must never truncate all later history and
            # trigger daily full-history re-fetches against Datadis quota.
            last_file_day = datetime.datetime.fromtimestamp(timestamps[-1], MADRID_TZ).date()
            grace_cutoff = max(start_date, last_file_day - datetime.timedelta(days=7))
            previous_day = datetime.datetime.fromtimestamp(timestamps[0], MADRID_TZ).date()
            hours = 0
            for ts in timestamps:
                day = datetime.datetime.fromtimestamp(ts, MADRID_TZ).date()
                if day == previous_day:
                    hours += 1
                elif previous_day < grace_cutoff or hours == madrid_day_hours(previous_day):
                    previous_day = day
                    hours = 1
                else:
                    consumptions = {
                        t: consumptions[t]
                        for t in timestamps
                        if datetime.datetime.fromtimestamp(t, MADRID_TZ).date() < previous_day
                    }
                    break
            else:
                if previous_day >= grace_cutoff and hours != madrid_day_hours(previous_day):
                    _LOGGER.info(
                        "%s: last stored day %s has %d hours — dropping it so the "
                        "next import re-fetches the missing ones",
                        file_path,
                        previous_day,
                        hours,
                    )
                    consumptions = {
                        t: consumptions[t]
                        for t in timestamps
                        if datetime.datetime.fromtimestamp(t, MADRID_TZ).date() < previous_day
                    }

        return consumptions, prices

    @staticmethod
    async def load_energy_data(
        hass: HomeAssistant, file_path: str, start_date: datetime.date | None = None
    ) -> tuple[dict[int, dict[str, Any]], dict[int, float]]:
        """Load cached consumption/prices from disk off the event loop."""
        return await hass.async_add_executor_job(
            EnchufadoCoordinator._read_energy_file, file_path, start_date
        )

    @staticmethod
    def _write_energy_file(
        file_path: str,
        consumptions: dict[int, dict[str, Any]],
        prices: dict[int, float],
    ) -> None:
        """Blocking: atomically write the energy CSV file. Call via executor.

        Writes to ``<file>.tmp`` and renames it into place after fsync: a
        crash, power loss or OOM kill mid-write can no longer truncate the
        existing ~2-year local history (which Datadis caps at 2 years and
        CNMC refuses to re-price, i.e. it is not fully re-fetchable).
        """
        timestamps = sorted(set(list(consumptions.keys()) + list(prices.keys())))
        tmp_path = f"{file_path}.tmp"
        with open(tmp_path, "w") as f:
            f.write("date,timestamp,consumption,price,reading_type\n")
            for ts in timestamps:
                date = datetime.datetime.fromtimestamp(ts, MADRID_TZ).strftime("%d/%m/%Y %H")
                c = consumptions.get(ts)
                consumption = "" if c is None else c["value"]
                reading_type = "" if c is None else c["reading_type"]
                price = "" if ts not in prices else prices[ts]
                f.write(f"{date},{ts},{consumption},{price},{reading_type}\n")
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_path, file_path)

    @staticmethod
    async def save_energy_data(
        hass: HomeAssistant,
        file_path: str,
        consumptions: dict[int, dict[str, Any]],
        prices: dict[int, float],
    ) -> None:
        """Persist consumption/prices to disk off the event loop."""
        await hass.async_add_executor_job(
            EnchufadoCoordinator._write_energy_file, file_path, consumptions, prices
        )

    @staticmethod
    def create_statistics(
        last_statistic_timestamp: int,
        consumptions: dict[int, dict[str, Any]],
        prices: dict[int, float],
        total_energy_consumption: float,
        total_energy_cost: float,
    ) -> tuple[list[StatisticData], list[StatisticData]]:
        """Hourly consumption/cost statistic rows resuming from last_statistic_timestamp.

        Missing consumption hours count as 0 kWh; missing prices as 0 €/kWh.
        """
        _LOGGER.debug(
            "create_statistics: last_ts=%s, consumptions=%d, prices=%d",
            last_statistic_timestamp, len(consumptions), len(prices),
        )
        day_energy_consumption = 0.0
        day_energy_cost = 0.0
        consumption_statistics = []
        cost_statistics = []
        timestamp = max(min(consumptions.keys()), last_statistic_timestamp + 3600)
        last_timestamp = max(consumptions.keys())

        while timestamp <= last_timestamp:
            c = consumptions.get(timestamp)
            consumption = c["value"] if c else 0.0
            total_energy_consumption += consumption
            day_energy_consumption += consumption
            if datetime.datetime.fromtimestamp(timestamp, MADRID_TZ).hour == 0:
                day_energy_consumption = consumption

            start = datetime.datetime.fromtimestamp(timestamp, datetime.UTC)
            consumption_statistics.append(
                StatisticData(start=start, state=day_energy_consumption, sum=total_energy_consumption)
            )

            price = prices.get(timestamp, 0.0)
            hour_cost = consumption * price
            total_energy_cost += hour_cost
            day_energy_cost += hour_cost
            if datetime.datetime.fromtimestamp(timestamp, MADRID_TZ).hour == 0:
                day_energy_cost = hour_cost
            cost_statistics.append(
                StatisticData(start=start, state=day_energy_cost, sum=total_energy_cost)
            )
            timestamp += 3600

        return consumption_statistics, cost_statistics

    # ------------------------------------------------------------------ billing

    @staticmethod
    def generate_monthly_periods(start_date, end_date, power_high, power_low):
        """Return a list of monthly billing-period dicts covering start_date..end_date."""
        periods = []
        current = start_date.replace(day=1)
        while current <= end_date:
            if current.month == 12:
                next_month = current.replace(year=current.year + 1, month=1, day=1)
            else:
                next_month = current.replace(month=current.month + 1, day=1)
            period_end = min(next_month - datetime.timedelta(days=1), end_date)
            periods.append(
                {
                    "start_date": current,
                    "end_date": period_end,
                    "power_high": power_high,
                    "power_low": power_low,
                }
            )
            current = next_month
        return periods

    @staticmethod
    def load_billing_periods(file_path):
        """Read billing periods from CSV (sync — call via async_add_executor_job)."""
        periods = []
        if not exists(file_path):
            return periods
        with open(file_path, "r") as f:
            header = f.readline().rstrip("\n").split(",")
            for line in f:
                parts = line.rstrip("\n").split(",")
                row = dict(zip(header, parts))
                try:
                    period = {
                        "start_date": datetime.datetime.strptime(row["start_date"], "%Y-%m-%d").date(),
                        "end_date": datetime.datetime.strptime(row["end_date"], "%Y-%m-%d").date(),
                        "power_high": float(row["power_high"]),
                        "power_low": float(row["power_low"]),
                    }
                    for field in ("total_cost", "total_consumption", "power_cost", "energy_cost", "rent_cost", "tax_cost"):
                        val = row.get(field, "")
                        period[field] = val if val in ("", "-") else float(val)
                    periods.append(period)
                except (ValueError, KeyError) as exc:
                    _LOGGER.warning("load_billing_periods: skipping row: %s (%s)", line.strip(), exc)
        return periods

    @staticmethod
    def save_billing_periods(file_path, billing_periods):
        """Write billing periods to CSV atomically (sync — call via executor).

        Same tmp+fsync+replace pattern as _write_energy_file: a power cut
        mid-write must not truncate the historical bill simulations, which
        CNMC refuses to recompute for old months.
        """
        tmp_path = f"{file_path}.tmp"
        with open(tmp_path, "w") as f:
            f.write(
                "start_date,end_date,power_high,power_low,"
                "total_cost,total_consumption,power_cost,energy_cost,rent_cost,tax_cost\n"
            )
            for p in billing_periods:
                f.write(
                    f"{p['start_date'].isoformat()},{p['end_date'].isoformat()},"
                    f"{p['power_high']},{p['power_low']},"
                    f"{p.get('total_cost', '')},"
                    f"{p.get('total_consumption', '')},"
                    f"{p.get('power_cost', '')},"
                    f"{p.get('energy_cost', '')},"
                    f"{p.get('rent_cost', '')},"
                    f"{p.get('tax_cost', '')}\n"
                )
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_path, file_path)

    async def get_billing_periods(self, consumptions):
        """Load existing periods from CSV and extend with any new calendar months."""
        existing = await self.hass.async_add_executor_job(
            self.load_billing_periods, self.billing_periods_file
        )
        if not consumptions:
            return existing

        existing_by_start = {p["start_date"]: p for p in existing}
        start_date = datetime.datetime.fromtimestamp(min(consumptions.keys()), MADRID_TZ).date()
        end_date = datetime.datetime.fromtimestamp(max(consumptions.keys()), MADRID_TZ).date()

        for p in self.generate_monthly_periods(
            start_date,
            end_date,
            self.power_high or 4.6,
            self.power_low or 4.6,
        ):
            existing_p = existing_by_start.get(p["start_date"])
            if existing_p is None:
                existing_by_start[p["start_date"]] = p
            elif p["end_date"] > existing_p["end_date"]:
                # The data range grew: either the current month advanced or a
                # month just closed (its end_date used to stay frozen at the
                # last "current month" refresh, i.e. today-2, silently leaving
                # its final days out of the bill). Extend it and force
                # recalculation by dropping the cost computed on the shorter
                # range. A period whose range did not grow keeps its cost, so
                # an unchanged cycle does not re-simulate the current month.
                existing_p["end_date"] = p["end_date"]
                for field in (
                    "total_cost",
                    "total_consumption",
                    "power_cost",
                    "energy_cost",
                    "rent_cost",
                    "tax_cost",
                ):
                    existing_p.pop(field, None)

        result = sorted(existing_by_start.values(), key=lambda p: p["start_date"])
        return result

    async def get_bill(self, billing_period, consumptions):
        """Extract consumption for one billing period and request CNMC estimate."""
        start_ts = madrid_timestamp(billing_period["start_date"])
        # Last second before the next Madrid midnight: +86399 assumes a 24 h
        # day, leaking the next day's 00:00 on spring-forward (23 h) and
        # dropping the last hour on fall-back (25 h).
        end_ts = madrid_timestamp(
            billing_period["end_date"] + datetime.timedelta(days=1)
        ) - 1

        period_consumptions = {
            ts: consumptions[ts]["value"]
            for ts in consumptions
            if start_ts <= ts <= end_ts
        }

        if not period_consumptions:
            _LOGGER.info(
                "get_bill: no consumption data for %s→%s",
                billing_period["start_date"], billing_period["end_date"],
            )
            return billing_period

        _LOGGER.info(
            "get_bill: calling CNMC for %s→%s (%d hours)",
            billing_period["start_date"], billing_period["end_date"], len(period_consumptions),
        )
        updated, _ = await calculate_bill(
            self.session,
            billing_period,
            self.cups or "",
            period_consumptions,
            self.zip_code or "",
        )
        return updated

    async def calculate_bills(self, billing_periods, consumptions, force_update=False):
        """Calculate CNMC bills for recent periods and publish enchufado.current_bill state."""
        if not billing_periods or not consumptions:
            return

        bills_number = 5
        ent_registry = er.async_get(self.hass)
        entity_id = ent_registry.async_get_entity_id("number", DOMAIN, "enchufado_bills_number")
        if entity_id:
            state = self.hass.states.get(entity_id)
            if state and state.state not in (None, "unknown", "unavailable"):
                try:
                    bills_number = int(float(state.state))
                except ValueError:
                    pass

        _LOGGER.info(
            "calculate_bills: processing %d periods, bills_number=%d",
            len(billing_periods), bills_number,
        )
        changed = False
        for period in billing_periods[-bills_number:]:
            has_cost = "total_cost" in period and period["total_cost"] not in ("", None)
            if force_update or not has_cost:
                try:
                    await self.get_bill(period, consumptions)
                except Exception as err:
                    _LOGGER.error(
                        "calculate_bills: error processing %s: %s",
                        period["start_date"], err,
                    )
                changed = True

        if changed:
            await self.hass.async_add_executor_job(
                self.save_billing_periods,
                self.billing_periods_file,
                billing_periods,
            )

        calculated = [
            p for p in billing_periods
            if "total_cost" in p and p["total_cost"] not in ("", None)
        ][-bills_number:]

        if not calculated:
            return

        latest = calculated[-1]
        total_cost = latest.get("total_cost", "-")
        state_value = f"{total_cost:.2f} €" if isinstance(total_cost, (int, float)) else str(total_cost)

        attributes = {
            "friendly_name": "Factura actual",
            "bills": [
                {
                    "start": p["start_date"].isoformat(),
                    "end": p["end_date"].isoformat(),
                    "total_cost": p.get("total_cost"),
                    "total_consumption": p.get("total_consumption"),
                    "power_cost": p.get("power_cost"),
                    "energy_cost": p.get("energy_cost"),
                    "rent_cost": p.get("rent_cost"),
                    "tax_cost": p.get("tax_cost"),
                }
                for p in calculated
            ],
        }

        # Skip the state write when nothing changed: identical state+attributes
        # would still fire a state-machine event and a recorder event row.
        current = self.hass.states.get(CURRENT_BILL_STATE)
        if current is not None and current.state == state_value and current.attributes == attributes:
            _LOGGER.debug("calculate_bills: current_bill unchanged, skipping state write")
        else:
            self.hass.states.async_set(CURRENT_BILL_STATE, state_value, attributes)
        _LOGGER.info("calculate_bills: published %d bills, latest=%.2f €", len(calculated), total_cost if isinstance(total_cost, (int, float)) else 0)

        # Insert enchufado:bill as an external statistic (one point per period)
        bill_stats = []
        cumulative = 0.0
        for p in billing_periods:
            tc = p.get("total_cost")
            if not isinstance(tc, (int, float)):
                continue
            cumulative += tc
            # Midnight in Madrid, not UTC: consumption/cost statistics start
            # at local midnight, so using UTC shifted the month start by 1-2 h.
            start = datetime.datetime.fromtimestamp(
                madrid_timestamp(p["start_date"]), datetime.UTC
            )
            bill_stats.append(StatisticData(start=start, state=tc, sum=cumulative))

        # Re-inserting the whole history on every cycle is pointless work for
        # the recorder queue: only publish when a period changed, when the
        # user forced it, or once after a restart (the statistic may not exist
        # in a fresh recorder yet).
        if bill_stats and (
            changed or force_update or not self.bill_stats_published
        ):
            async_add_external_statistics(self.hass, self.bill_metadata, bill_stats)
            self.bill_stats_published = True
