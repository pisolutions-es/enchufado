"""Datadis private API client.

Implements authentication and data fetching directly against
https://datadis.es/private-api without external library dependencies.
"""
import asyncio
import datetime
import json
import logging
import math
import os
import random
import re
import time

import aiohttp

from .util import MADRID_TZ, madrid_timestamp

_LOGGER = logging.getLogger(__name__)

_URL_TOKEN = "https://datadis.es/nikola-auth/tokens/login"
_URL_SUPPLIES = "https://datadis.es/api-private/api/get-supplies-v2"
_URL_CONSUMPTION = "https://datadis.es/api-private/api/get-consumption-data-v2"
_URL_CONTRACT = "https://datadis.es/api-private/api/get-contract-detail-v2"

_TIMEOUT = aiohttp.ClientTimeout(total=60, connect=15)
_MAX_RETRIES = 3  # extra attempts after the first for transient failures
_BACKOFF_BASE = 1.0  # seconds; exponential with full jitter, capped at 60s

_session: aiohttp.ClientSession | None = None
_quota_blocked_until: float = 0.0  # unix ts; 429s with no Retry-After block the day

DISTRIBUTOR_CODES = {
    "1": "Viesgo",
    "2": "E-distribución",
    "3": "E-redes",
    "4": "ASEME",
    "5": "UFD",
    "6": "EOSA",
    "7": "CIDE",
    "8": "IDE",
}


async def _sleep(seconds: float) -> None:
    """Wait helper; tests patch this indirection instead of asyncio.sleep."""
    await asyncio.sleep(seconds)


def _as_float(value) -> float | None:
    """Parse a numeric API value, rejecting bools and non-finite (NaN/inf)."""
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        return None
    try:
        out = float(value)
    except ValueError:
        return None
    return out if math.isfinite(out) else None


def _next_midnight() -> float:
    """Unix timestamp of the next midnight in peninsular Spain (quota reset)."""
    now = datetime.datetime.now(MADRID_TZ)
    return datetime.datetime(
        now.year, now.month, now.day, tzinfo=MADRID_TZ
    ).timestamp() + 86400


def _retry_delay(attempt: int, retry_after: str | None) -> float | None:
    """Seconds to wait before the next attempt; None means do not retry.

    A Retry-After header wins (clamped to [1s, 1h]) but is ALSO capped by the
    attempt budget: without this cap a server that keeps answering 429/5xx
    with a Retry-After header would make the caller loop forever (each sleep
    up to the 1 h clamp), permanently wedging the import task and the
    ``import_running`` guard with it. After ``_MAX_RETRIES`` attempts the
    caller returns the last status instead, which surfaces as a repair issue.
    Otherwise: exponential backoff with jitter.
    """
    if retry_after:
        try:
            if attempt >= _MAX_RETRIES:
                return None
            return max(1.0, min(float(retry_after), 3600.0))
        except ValueError:
            pass  # HTTP-date form; fall back to exponential backoff
    if attempt >= _MAX_RETRIES:
        return None
    return min(60.0, _BACKOFF_BASE * (2**attempt)) * random.uniform(0.5, 1.5)


async def _get_session() -> aiohttp.ClientSession:
    """Shared ClientSession (connection pool + timeouts across requests)."""
    global _session
    if _session is None or _session.closed:
        _session = aiohttp.ClientSession(timeout=_TIMEOUT)
    return _session


async def close_session() -> None:
    """Close the shared session; called on integration unload."""
    global _session
    if _session is not None and not _session.closed:
        await _session.close()
    _session = None


def quota_blocked_until() -> float:
    """Unix timestamp until which Datadis requests are short-circuited (0 = none).

    Exposed for diagnostics: the quota window survives restarts, so support
    needs to know whether an "empty" import is really a 429 hold-off.
    """
    return _quota_blocked_until


def _redact(text: str) -> str:
    """Strip query strings from URLs embedded in error/exception text.

    aiohttp puts the full request URL in ClientError messages, and Datadis
    carries the CUPS and the authorized NIF in the query string. Those
    messages land in HA logs that users paste into public issues.
    """
    return re.sub(r"\?[^\s'\"]*", "?<redacted>", str(text))


async def _request(token: str, url: str, params: dict) -> tuple:
    """Authenticated GET with timeout, retries and Retry-After support.

    Returns (data, status): (None, None) when retries are exhausted or a
    network error persisted, (None, status) on a non-retryable error status.
    A 429 that keeps repeating without Retry-After is treated as the daily
    quota being exhausted: further requests short-circuit until midnight.
    """
    global _quota_blocked_until
    if time.time() < _quota_blocked_until:
        _LOGGER.debug("Datadis: daily quota window active, skipping request")
        return None, 429

    headers = {"Authorization": f"Bearer {token}", "Accept-Encoding": "identity"}
    attempt = 0
    while True:
        try:
            session = await _get_session()
            async with session.get(url, params=params, headers=headers) as resp:
                if resp.status == 200:
                    try:
                        return await resp.json(content_type=None), 200
                    except (aiohttp.ContentTypeError, ValueError):
                        # A 200 with a non-JSON body (captive portal, WAF
                        # HTML page) is deterministic — retrying just burns
                        # quota. Fail fast.
                        body = await resp.text()
                        _LOGGER.warning(
                            "Datadis %s returned non-JSON body (status 200): %s",
                            url, body[:120],
                        )
                        return None, 200
                if resp.status == 429 or resp.status >= 500:
                    delay = _retry_delay(attempt, resp.headers.get("Retry-After"))
                    if delay is None:
                        if resp.status == 429:
                            _quota_blocked_until = _next_midnight()
                            # File write must not run on the event loop.
                            await asyncio.to_thread(Datadis.persist_quota_state)
                            _LOGGER.warning(
                                "Datadis: repeated 429 without Retry-After — "
                                "assuming daily quota exhausted until %s",
                                datetime.datetime.fromtimestamp(
                                    _quota_blocked_until, MADRID_TZ
                                ).isoformat(),
                            )
                        else:
                            _LOGGER.warning(
                                "Datadis %s → %s after %d retries", url, resp.status, attempt
                            )
                        return None, resp.status
                    _LOGGER.debug(
                        "Datadis %s → %s, retrying in %.1fs", url, resp.status, delay
                    )
                    await _sleep(delay)
                    attempt += 1
                    continue
                text = await resp.text()
                _LOGGER.warning("Datadis %s → %s: %s", url, resp.status, text[:200])
                return None, resp.status
        except asyncio.CancelledError:
            raise
        except Exception as err:
            delay = _retry_delay(attempt, None)
            if delay is None:
                _LOGGER.error("Datadis request failed: %s: %s", type(err).__name__, _redact(err))
                return None, None
            _LOGGER.debug(
                "Datadis request failed (%s: %s), retrying in %.1fs",
                type(err).__name__,
                _redact(err),
                delay,
            )
            await _sleep(delay)
            attempt += 1


async def async_login(username: str, password: str) -> str | None:
    """POST credentials to Datadis and return the Bearer token, or None on failure.

    The endpoint is expected to return the raw token as text. A 200 whose body
    looks like an HTML page (WAF/redirect interstitial) or is empty is treated
    as a failure instead of storing garbage as the token.
    """
    attempt = 0
    while True:
        try:
            session = await _get_session()
            async with session.post(_URL_TOKEN, data={"username": username, "password": password}) as resp:
                if resp.status == 200:
                    body = (await resp.text()).strip()
                    if not body or body[:1] in "<{" or "DOCTYPE" in body[:200]:
                        _LOGGER.error(
                            "Datadis login returned an unexpected %d-byte body (looks like HTML, not a token)",
                            len(body),
                        )
                        return None
                    return body
                text = await resp.text()
                if resp.status >= 500 or resp.status == 429:
                    delay = _retry_delay(attempt, resp.headers.get("Retry-After"))
                    if delay is not None:
                        await _sleep(delay)
                        attempt += 1
                        continue
                _LOGGER.error("Datadis login failed (%s): %s", resp.status, _redact(text[:200]))
                return None
        except asyncio.CancelledError:
            raise
        except Exception as err:
            delay = _retry_delay(attempt, None)
            if delay is None:
                _LOGGER.error("Datadis login exception: %s: %s", type(err).__name__, _redact(err))
                return None
            await _sleep(delay)
            attempt += 1


async def async_get_supplies(token: str, authorized_nif: str | None = None) -> list[dict]:
    """Return a list of supply points for the authenticated user."""
    params = {}
    if authorized_nif:
        params["authorizedNif"] = authorized_nif

    data, _ = await _request(token, _URL_SUPPLIES, params)
    if not data:
        return []

    # API may return {"supplies": [...]} or a plain list
    items = data.get("supplies", data) if isinstance(data, dict) else data
    if not isinstance(items, list):
        _LOGGER.warning("Datadis supplies: unexpected payload type %s", type(items).__name__)
        return []
    supplies = []
    for item in items:
        if not isinstance(item, dict) or not all(k in item for k in ("cups", "pointType", "distributorCode")):
            continue
        point_type = _as_float(item["pointType"])
        if point_type is None:
            continue
        cups = item["cups"]
        if not isinstance(cups, str) or not cups:
            continue
        supplies.append({
            "cups": cups,
            "point_type": int(point_type),
            "distributor_code": str(item["distributorCode"]),
            "distributor_name": DISTRIBUTOR_CODES.get(str(item["distributorCode"]), str(item["distributorCode"])),
            "address": item.get("address"),
            "postal_code": item.get("postalCode"),
            "valid_from": item.get("validDateFrom"),
            "valid_to": item.get("validDateTo"),
        })
    return supplies


async def async_get_contract_detail(
    token: str,
    cups: str,
    distributor_code: str,
    authorized_nif: str | None = None,
) -> dict | None:
    """Return the most recent active contract for the given CUPS, or None."""
    params = {"cups": cups, "distributorCode": distributor_code}
    if authorized_nif:
        params["authorizedNif"] = authorized_nif

    data, _ = await _request(token, _URL_CONTRACT, params)
    if not data:
        return None

    items = data.get("contract", data) if isinstance(data, dict) else data
    if not isinstance(items, list) or not items:
        if not isinstance(items, list):
            _LOGGER.warning("Datadis contract detail: unexpected payload type %s", type(items).__name__)
        return None

    # Pick the most recently started contract
    contracts = sorted(
        (c for c in items if isinstance(c, dict)),
        key=lambda c: str(c.get("startDate", "")),
        reverse=True,
    )
    return contracts[0] if contracts else None


class Datadis:
    """Runtime state for the Datadis connection (set once per HA entry load)."""

    username: str = None
    password: str = None
    cups: str = None
    distributor_code: str = None
    point_type: int = None
    authorized_nif: str = None
    _token: str = None
    # Last fetch health signal for the repair flows: None (healthy),
    # "auth" (login/token rejected), "quota" (daily quota exhausted),
    # "network" (endpoint unreachable / repeated server errors).
    last_error: str | None = None

    user_files_path: str = ""

    @staticmethod
    def _quota_state_path() -> str:
        return f"{Datadis.user_files_path}/datadis_quota_state.json"

    @staticmethod
    def persist_quota_state() -> None:
        """Persist the quota window so restarts/reloads don't re-burn quota.

        Blocking on purpose: callers run it off the event loop
        (``asyncio.to_thread``). The write is atomic (tmp + replace) so a
        crash mid-write cannot leave a truncated JSON that load_quota_state
        would silently ignore.
        """
        global _quota_blocked_until
        if not Datadis.user_files_path:
            return
        path = Datadis._quota_state_path()
        tmp_path = f"{path}.tmp"
        try:
            with open(tmp_path, "w") as f:
                json.dump({"blocked_until": _quota_blocked_until}, f)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp_path, path)
        except OSError as err:
            _LOGGER.debug("Datadis: could not persist quota state: %s", err)

    @staticmethod
    def load_quota_state() -> None:
        """Restore the quota window after a restart/reload."""
        global _quota_blocked_until
        if not Datadis.user_files_path:
            return
        try:
            with open(Datadis._quota_state_path()) as f:
                _quota_blocked_until = float(json.load(f).get("blocked_until", 0.0))
        except (OSError, ValueError):
            pass
        if time.time() < _quota_blocked_until:
            _LOGGER.info(
                "Datadis: quota window restored, requests skipped until %s",
                datetime.datetime.fromtimestamp(_quota_blocked_until, MADRID_TZ).isoformat(),
            )

    @staticmethod
    def setup(username, password, cups, distributor_code, point_type, authorized_nif=None):
        Datadis.username = username
        Datadis.password = password
        Datadis.cups = cups
        Datadis.distributor_code = str(distributor_code)
        Datadis.point_type = int(point_type)
        Datadis.authorized_nif = authorized_nif
        Datadis._token = None
        Datadis.last_error = None

    @staticmethod
    async def _ensure_token() -> bool:
        if time.time() < _quota_blocked_until:
            _LOGGER.debug("Datadis: quota window active, skipping login")
            return False
        if Datadis._token:
            return True
        token = await async_login(Datadis.username, Datadis.password)
        if token:
            Datadis._token = token
            return True
        return False

    @staticmethod
    async def consumptions(start_date: datetime.date, end_date: datetime.date) -> dict:
        """Fetch hourly consumption from Datadis for the given date range.

        Returns {unix_timestamp: {'value': kwh, 'reading_type': 'R'|'E'}}
        Compatible with pvpc_energy coordinator interface.
        Timestamps are local (Madrid) Unix epoch.
        Sets Datadis.last_error for the integration's repair issues.
        """
        if not all([Datadis.cups, Datadis.distributor_code, Datadis.point_type]):
            _LOGGER.error("Datadis not configured — call Datadis.setup() first")
            return {}

        # The daily quota window is not an authentication failure: reporting
        # "auth" here made Repairs ask for a new password while the stored
        # credentials were fine.
        if time.time() < _quota_blocked_until:
            _LOGGER.debug("Datadis: daily quota window active, skipping consumption fetch")
            Datadis.last_error = "quota"
            return {}

        if not await Datadis._ensure_token():
            Datadis.last_error = "auth"
            return {}

        params = {
            "cups": Datadis.cups,
            "distributorCode": Datadis.distributor_code,
            "startDate": start_date.strftime("%Y/%m"),
            "endDate": end_date.strftime("%Y/%m"),
            "measurementType": "0",  # 0 = hourly
            "pointType": str(Datadis.point_type),
        }
        if Datadis.authorized_nif:
            params["authorizedNif"] = Datadis.authorized_nif

        data, status = await _request(Datadis._token, _URL_CONSUMPTION, params)

        # On 401 the token may have expired — refresh once (not on 429 rate-limit)
        if data is None and status == 401:
            Datadis._token = None
            if not await Datadis._ensure_token():
                Datadis.last_error = "auth"
                return {}
            data, status = await _request(Datadis._token, _URL_CONSUMPTION, params)

        if not data:
            if data is None:
                # empty-but-successful payloads parse to {} (legitimately empty
                # range); only a failed request is an error signal
                if status == 429:
                    Datadis.last_error = "quota"
                elif status is None or (status and status >= 500):
                    Datadis.last_error = "network"
                else:
                    Datadis.last_error = None
            return {}

        Datadis.last_error = None
        records = data if isinstance(data, list) else data.get("timeCurve", []) if isinstance(data, dict) else []
        if not isinstance(records, list):
            _LOGGER.warning("Datadis consumptions: unexpected payload type %s", type(records).__name__)
            return {}
        result = {}
        day_offset = 0
        offset_day = None
        for item in records:
            try:
                raw_hour = int(item["time"].split(":")[0]) - 1  # "01:00" → hour 0
                day_date = datetime.datetime.strptime(item["date"], "%Y/%m/%d").date()
                # "25:00" exists on the 25-hour DST day; strptime rejects it.
                if not (start_date <= day_date <= end_date) or not (0 <= raw_hour <= 24):
                    continue
                value = _as_float(item["consumptionKWh"])
                if value is None or value < 0:  # kWh can never be negative
                    _LOGGER.debug("Skipping invalid consumption value: %r", item.get("consumptionKWh"))
                    continue
                # Walk the real timeline from local midnight instead of
                # building a naive datetime and localizing it with fold=0: on
                # the last Sunday of October the 02:00 hour happens twice
                # (CEST then CET) and localizing both collapsed them onto the
                # same timestamp, silently dropping an hour and leaving a
                # 2-hour hole that CNMC rejects.
                if day_date != offset_day:
                    offset_day = day_date
                    day_offset = 0
                ts = madrid_timestamp(day_date) + raw_hour * 3600 + day_offset
                if ts in result:
                    # Distributors that repeat "03:00" instead of sending
                    # "25:00": the second occurrence is one hour later on the
                    # real timeline, and every later hour shifts with it.
                    day_offset += 3600
                    ts += 3600
                result[ts] = {
                    "value": value,
                    "reading_type": "R" if item.get("obtainMethod") == "Real" else "E",
                }
            except (KeyError, ValueError, TypeError, AttributeError) as err:
                _LOGGER.debug("Skipping consumption record %s: %s", item, err)

        _LOGGER.info(
            "Datadis: fetched %d consumption records (%s → %s)", len(result), start_date, end_date
        )
        return result
