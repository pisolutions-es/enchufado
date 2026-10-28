"""REE/ESIOS API client for PVPC prices.

Derived from pvpc_energy by yinyang17 (https://github.com/yinyang17/pvpc_energy).
"""
import asyncio
import datetime
import logging
import math

import aiohttp
from homeassistant.helpers.aiohttp_client import async_create_clientsession

_LOGGER = logging.getLogger(__name__)

_TIMEOUT = aiohttp.ClientTimeout(total=60, connect=15)

_MAX_ATTEMPTS = 3  # total attempts for transient failures (5xx/429/network)
_BACKOFF_BASE = 2.0  # seconds; doubled per attempt


async def _sleep(seconds: float) -> None:
    """Wait helper; tests patch this indirection instead of asyncio.sleep."""
    await asyncio.sleep(seconds)


class REE:
    _url = "https://api.esios.ree.es/indicators/1001?geo_ids[]=8741&start_date={start_date}&end_date={end_date}"

    def __init__(
        self,
        hass,
        token: str | None = None,
        session: aiohttp.ClientSession | None = None,
    ) -> None:
        self.hass = hass
        self._token: str | None = token
        # Health signal for the repair flows: None healthy, "auth" token rejected,
        # "network" unreachable/malformed, "no_token" missing.
        self.last_error: str | None = None
        self._session: aiohttp.ClientSession | None = session
        self._owns_session: bool = session is None

    async def _ensure_session(self) -> aiohttp.ClientSession:
        """Return the active ClientSession, creating one via HA if needed."""
        if self._session is None or getattr(self._session, "closed", False):
            self._session = async_create_clientsession(
                self.hass,
                timeout=_TIMEOUT,
                cookie_jar=aiohttp.CookieJar(unsafe=True),
            )
            self._owns_session = True
        return self._session

    @staticmethod
    def _headers(token):
        return {
            "Accept": "application/json; application/vnd.esios-api-v2+json",
            "Content-Type": "application/json",
            "Host": "api.esios.ree.es",
            "x-api-key": token,
        }

    async def pvpc(self, start_date, end_date):
        """Hourly PVPC prices as {unix_ts: €/kWh}; None on hard failure, {} if empty.

        Negative prices (real in the spot market) are kept. Malformed entries
        are skipped, and a payload without the expected structure is treated
        as a hard failure so the caller stops the chunk loop.
        """
        _LOGGER.debug("REE.pvpc: %s -> %s", start_date.isoformat(), end_date.isoformat())
        url = self._url.format(
            start_date=start_date.strftime("%Y-%m-%d"),
            end_date=end_date.strftime("%Y-%m-%dT23%%3A00%%3A00"),
        )
        response = None
        attempt = 0
        while True:
            try:
                session = await self._ensure_session()
                async with session.get(url, headers=self._headers(self._token), timeout=_TIMEOUT) as resp:
                    if resp.status == 200:
                        try:
                            response = await resp.json(content_type=None)
                        except ValueError:
                            _LOGGER.warning("REE.pvpc: 200 with non-JSON body")
                            return None
                        break
                    if resp.status in (401, 403):
                        # Token rejected: deterministic, retrying only burns time.
                        _LOGGER.warning("REE.pvpc: unexpected status %s", resp.status)
                        self.last_error = "auth"
                        return None
                    # 429/5xx are transient: ESIOS returns occasional 503s and
                    # a single failure used to abort the whole 28-day chunk
                    # loop, so no price was imported until the next day.
                    if attempt + 1 < _MAX_ATTEMPTS and (resp.status == 429 or resp.status >= 500):
                        delay = _BACKOFF_BASE * (2 ** attempt)
                        _LOGGER.debug(
                            "REE.pvpc: status %s, retrying in %.0fs (attempt %d/%d)",
                            resp.status, delay, attempt + 1, _MAX_ATTEMPTS,
                        )
                        await _sleep(delay)
                        attempt += 1
                        continue
                    _LOGGER.warning("REE.pvpc: unexpected status %s", resp.status)
                    self.last_error = "network"
                    return None
            except (aiohttp.ClientError, TimeoutError) as err:
                if attempt + 1 < _MAX_ATTEMPTS:
                    delay = _BACKOFF_BASE * (2 ** attempt)
                    _LOGGER.debug(
                        "REE.pvpc request failed (%s: %s), retrying in %.0fs",
                        type(err).__name__, err, delay,
                    )
                    await _sleep(delay)
                    attempt += 1
                    continue
                _LOGGER.warning("REE.pvpc request failed: %s: %s", type(err).__name__, err)
                self.last_error = "network"
                return None

        values = response.get("indicator", {}).get("values") if isinstance(response, dict) else None
        if values is None:
            _LOGGER.warning("REE.pvpc: malformed payload (keys: %s)",
                            list(response) if isinstance(response, dict) else type(response).__name__)
            self.last_error = "network"
            return None

        self.last_error = None

        result = {}
        for value in values:
            try:
                ts = int(datetime.datetime.fromisoformat(value["datetime"]).timestamp())
                kwh_price = round(float(value["value"]) / 1000, 5)  # MWh → €/kWh
                if not math.isfinite(kwh_price):
                    continue
                result[ts] = kwh_price
            except (KeyError, TypeError, ValueError):
                continue
        _LOGGER.debug("REE.pvpc: got %d price records", len(result))
        return result

    async def close(self) -> None:
        """Close the client session if owned by this instance."""
        if self._owns_session and self._session is not None and not self._session.closed:
            await self._session.close()
        self._session = None
