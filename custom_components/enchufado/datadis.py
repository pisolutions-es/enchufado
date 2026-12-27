"""Datadis private API client.

Implements authentication and data fetching directly against
https://datadis.es/private-api without external library dependencies.
"""
import asyncio
import base64
import datetime
import json
import logging
import math
import os
import random
import time

import aiohttp
from homeassistant.helpers.aiohttp_client import async_create_clientsession

from .util import MADRID_TZ, madrid_timestamp, redact_url

_LOGGER = logging.getLogger(__name__)

_URL_TOKEN = "https://datadis.es/nikola-auth/tokens/login"
_URL_SUPPLIES = "https://datadis.es/api-private/api/get-supplies-v2"
_URL_CONSUMPTION = "https://datadis.es/api-private/api/get-consumption-data-v2"
_URL_CONTRACT = "https://datadis.es/api-private/api/get-contract-detail-v2"

_TIMEOUT = aiohttp.ClientTimeout(total=60, connect=15)
_MAX_RETRIES = 3  # extra attempts after the first for transient 5xx/network failures
_MAX_429_RETRIES = 1  # at most 1 retry on 429 with Retry-After; 0 on bare 429
_MAX_RETRY_AFTER_429 = 60.0  # never stall or burn quota on huge Retry-After
_BACKOFF_BASE = 1.0  # seconds; exponential with full jitter, capped at 60s
MIN_FETCH_INTERVAL_S = 12 * 3600  # 12h cooldown between non-forced Datadis fetches
_DEFAULT_TOKEN_TTL_S = 18 * 3600  # conservative fallback when JWT has no exp claim
_TOKEN_EXPIRY_BUFFER_S = 300.0  # refresh 5 min before JWT exp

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


def _decode_jwt_exp(token: str) -> float:
    """Extract JWT ``exp`` (minus safety buffer), or return a conservative TTL."""
    fallback = time.time() + _DEFAULT_TOKEN_TTL_S
    parts = (token or "").split(".")
    if len(parts) != 3:
        return fallback
    try:
        padded = parts[1] + "=" * (-len(parts[1]) % 4)
        payload = json.loads(base64.urlsafe_b64decode(padded.encode("ascii")).decode("utf-8"))
        exp = float(payload["exp"])
        if math.isfinite(exp) and exp > time.time():
            return max(time.time(), exp - _TOKEN_EXPIRY_BUFFER_S)
    except Exception:
        pass
    return fallback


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
    next_day = now.date() + datetime.timedelta(days=1)
    return datetime.datetime(
        next_day.year, next_day.month, next_day.day, tzinfo=MADRID_TZ
    ).timestamp()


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


async def _request(
    session: aiohttp.ClientSession,
    token: str,
    url: str,
    params: dict,
    quota=None,
) -> tuple:
    """Authenticated GET with timeout, retries and Retry-After support.

    Returns (data, status): (None, None) when retries are exhausted or a
    network error persisted, (None, status) on a non-retryable error status.
    A 429 that keeps repeating without Retry-After is treated as the daily
    quota being exhausted: further requests short-circuit until midnight.

    ``quota`` is the owning ``Datadis`` instance, or None for one-off calls
    made from the config flow (there is no entry yet, so there is no quota
    window to consult or persist).
    """
    if quota is not None and time.time() < quota.quota_blocked_until():
        _LOGGER.debug("Datadis: daily quota window active, skipping request")
        return None, 429

    headers = {"Authorization": f"Bearer {token}", "Accept-Encoding": "identity"}
    attempt = 0
    while True:
        try:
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
                if resp.status == 429:
                    retry_after = resp.headers.get("Retry-After")
                    if retry_after is None:
                        # Bare 429 = daily quota exhausted. Fail fast on the
                        # first response instead of burning 3 extra retries.
                        if quota is not None:
                            quota.set_quota_blocked_until(_next_midnight())
                            await asyncio.to_thread(quota.persist_quota_state)
                            _LOGGER.warning(
                                "Datadis: 429 without Retry-After — "
                                "daily quota exhausted, skipping requests until %s",
                                datetime.datetime.fromtimestamp(
                                    quota.quota_blocked_until(), MADRID_TZ
                                ).isoformat(),
                            )
                        else:
                            _LOGGER.warning("Datadis %s → 429 without Retry-After", url)
                        return None, 429
                    if attempt >= _MAX_429_RETRIES:
                        _LOGGER.warning(
                            "Datadis %s → 429 with Retry-After persisted after %d retry",
                            url,
                            attempt,
                        )
                        return None, 429
                    delay = _retry_delay(attempt, retry_after)
                    if delay is None:
                        return None, 429
                    delay = min(delay, _MAX_RETRY_AFTER_429)
                    _LOGGER.debug(
                        "Datadis %s → 429, retrying once in %.1fs", url, delay
                    )
                    await _sleep(delay)
                    attempt += 1
                    continue
                if resp.status >= 500:
                    retry_after = resp.headers.get("Retry-After")
                    delay = _retry_delay(attempt, retry_after)
                    if delay is None:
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
                _LOGGER.error("Datadis request failed: %s: %s", type(err).__name__, redact_url(err))
                return None, None
            _LOGGER.debug(
                "Datadis request failed (%s: %s), retrying in %.1fs",
                type(err).__name__,
                redact_url(err),
                delay,
            )
            await _sleep(delay)
            attempt += 1


async def _login_with_reason(
    session: aiohttp.ClientSession, username: str, password: str, quota=None
) -> tuple[str | None, str | None]:
    """POST credentials to Datadis; return (token, None) or (None, error_reason).

    The error reason mirrors the health signals used by the repair issues:
    "auth" when Datadis rejects the credentials (401/403), "quota" for a
    429 and "network" for connectivity failures, server errors or
    an unexpected (HTML/empty) body. Distinguishing them keeps a network
    outage from triggering a password reauthentication prompt.
    """
    attempt = 0
    while True:
        try:
            async with session.post(_URL_TOKEN, data={"username": username, "password": password}) as resp:
                if resp.status == 200:
                    body = (await resp.text()).strip()
                    if not body or body[:1] in "<{" or "DOCTYPE" in body[:200]:
                        _LOGGER.error(
                            "Datadis login returned an unexpected %d-byte body (looks like HTML, not a token)",
                            len(body),
                        )
                        return None, "network"
                    return body, None
                text = await resp.text()
                if resp.status == 429:
                    retry_after = resp.headers.get("Retry-After")
                    if retry_after is None:
                        if quota is not None:
                            quota.set_quota_blocked_until(_next_midnight())
                            await asyncio.to_thread(quota.persist_quota_state)
                        _LOGGER.error("Datadis login failed (429 without Retry-After): %s", redact_url(text[:200]))
                        return None, "quota"
                    if attempt < _MAX_429_RETRIES:
                        delay = _retry_delay(attempt, retry_after)
                        if delay is not None:
                            await _sleep(min(delay, _MAX_RETRY_AFTER_429))
                            attempt += 1
                            continue
                    if quota is not None:
                        quota._last_fetch_at = time.time()
                        await asyncio.to_thread(quota.persist_quota_state)
                    _LOGGER.error("Datadis login failed (429): %s", redact_url(text[:200]))
                    return None, "quota"
                if resp.status >= 500:
                    delay = _retry_delay(attempt, resp.headers.get("Retry-After"))
                    if delay is not None:
                        await _sleep(delay)
                        attempt += 1
                        continue
                _LOGGER.error("Datadis login failed (%s): %s", resp.status, redact_url(text[:200]))
                if resp.status in (401, 403):
                    return None, "auth"
                return None, "network"
        except asyncio.CancelledError:
            raise
        except Exception as err:
            delay = _retry_delay(attempt, None)
            if delay is None:
                _LOGGER.error("Datadis login exception: %s: %s", type(err).__name__, redact_url(err))
                return None, "network"
            await _sleep(delay)
            attempt += 1


async def async_login(session: aiohttp.ClientSession, username: str, password: str) -> str | None:
    """POST credentials to Datadis and return the Bearer token, or None on failure.

    The endpoint is expected to return the raw token as text. A 200 whose body
    looks like an HTML page (WAF/redirect interstitial) or is empty is treated
    as a failure instead of storing garbage as the token.
    """
    token, _reason = await _login_with_reason(session, username, password)
    return token


async def async_get_supplies(
    session: aiohttp.ClientSession, token: str, authorized_nif: str | None = None
) -> list[dict]:
    """Return a list of supply points for the authenticated user."""
    params = {}
    if authorized_nif:
        params["authorizedNif"] = authorized_nif

    data, _ = await _request(session, token, _URL_SUPPLIES, params)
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
    session: aiohttp.ClientSession,
    token: str,
    cups: str,
    distributor_code: str,
    authorized_nif: str | None = None,
) -> dict | None:
    """Return the most recent active contract for the given CUPS, or None."""
    params = {"cups": cups, "distributorCode": distributor_code}
    if authorized_nif:
        params["authorizedNif"] = authorized_nif

    data, _ = await _request(session, token, _URL_CONTRACT, params)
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
    """Instance state and API client for a single Datadis supply point."""

    def __init__(
        self,
        hass,
        user_files_path: str,
        username: str | None,
        password: str | None,
        cups: str | None,
        distributor_code: str | int | None,
        point_type: int | str | None,
        authorized_nif: str | None = None,
        session: aiohttp.ClientSession | None = None,
    ) -> None:
        self.hass = hass
        self.user_files_path: str = user_files_path
        self.username: str | None = username
        self.password: str | None = password
        self.cups: str | None = cups
        self.distributor_code: str | None = (
            str(distributor_code) if distributor_code is not None else None
        )
        self.point_type: int | None = int(point_type) if point_type is not None else None
        self.authorized_nif: str | None = authorized_nif
        self._session: aiohttp.ClientSession | None = session
        self._owns_session: bool = session is None
        self._token: str | None = None
        self._token_expires_at: float = 0.0
        # Last fetch health signal for the repair flows: None (healthy),
        # "auth" (login/token rejected), "quota" (daily quota exhausted),
        # "network" (endpoint unreachable / repeated server errors).
        self.last_error: str | None = None
        self._login_error: str | None = None
        self._quota_blocked_until: float = 0.0
        self._last_fetch_at: float = 0.0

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

    def quota_blocked_until(self) -> float:
        """Unix timestamp until which Datadis requests are short-circuited (0 = none).

        Exposed for diagnostics: the quota window survives restarts, so support
        needs to know whether an "empty" import is really a 429 hold-off.
        """
        return self._quota_blocked_until

    def set_quota_blocked_until(self, blocked_until: float) -> None:
        """Record the daily quota hold-off window for this entry."""
        self._quota_blocked_until = blocked_until

    def last_fetch_at(self) -> float:
        """Unix timestamp of the last completed/rate-limited Datadis fetch."""
        return self._last_fetch_at

    def cooldown_remaining(self, min_interval_s: float = MIN_FETCH_INTERVAL_S) -> float:
        """Seconds remaining before another non-forced Datadis fetch is allowed."""
        if self._last_fetch_at <= 0:
            return 0.0
        return max(0.0, (self._last_fetch_at + min_interval_s) - time.time())

    def _quota_state_path(self) -> str:
        return f"{self.user_files_path}/datadis_quota_state.json"

    def persist_quota_state(self) -> None:
        """Persist quota window, fetch cooldown, and valid JWT across restarts.

        Blocking on purpose: callers run it off the event loop
        (``asyncio.to_thread``). Written atomically with 0600 permissions so
        the cached JWT is not world-readable.
        """
        if not self.user_files_path:
            return
        path = self._quota_state_path()
        tmp_path = f"{path}.tmp"
        payload = {
            "blocked_until": self._quota_blocked_until,
            "last_fetch_at": self._last_fetch_at,
        }
        if self._token and self._token_expires_at > time.time():
            payload["token"] = self._token
            payload["token_expires_at"] = self._token_expires_at
        try:
            fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w") as f:
                json.dump(payload, f)
                f.flush()
                os.fsync(f.fileno())
            os.chmod(tmp_path, 0o600)
            os.replace(tmp_path, path)
        except OSError as err:
            _LOGGER.debug("Datadis: could not persist quota state: %s", err)

    def load_quota_state(self) -> None:
        """Restore quota window, fetch cooldown, and unexpired JWT after restart."""
        if not self.user_files_path:
            return
        blocked_until = 0.0
        last_fetch_at = 0.0
        token = None
        token_expires_at = 0.0
        try:
            with open(self._quota_state_path()) as f:
                data = json.load(f)
            if isinstance(data, dict):
                blocked_until = float(data.get("blocked_until", 0.0))
                last_fetch_at = float(data.get("last_fetch_at", 0.0) or 0.0)
                raw_tok = data.get("token")
                raw_exp = float(data.get("token_expires_at", 0.0) or 0.0)
                if isinstance(raw_tok, str) and raw_tok and raw_exp > time.time():
                    token = raw_tok
                    token_expires_at = raw_exp
        except (OSError, ValueError, TypeError):
            blocked_until = 0.0
            last_fetch_at = 0.0
            token = None
            token_expires_at = 0.0
        self._quota_blocked_until = blocked_until
        self._last_fetch_at = last_fetch_at
        if token is not None and not self._token:
            self._token = token
            self._token_expires_at = token_expires_at
        if time.time() < self._quota_blocked_until:
            self.last_error = "quota"
            _LOGGER.info(
                "Datadis: quota window restored, requests skipped until %s",
                datetime.datetime.fromtimestamp(self._quota_blocked_until, MADRID_TZ).isoformat(),
            )

    async def _request(self, token: str, url: str, params: dict) -> tuple:
        """Authenticated GET bound to this entry's session and quota window."""
        session = await self._ensure_session()
        return await _request(session, token, url, params, quota=self)

    async def _ensure_token(self) -> bool:
        if time.time() < self._quota_blocked_until:
            _LOGGER.debug("Datadis: quota window active, skipping login")
            self._login_error = "quota"
            return False
        if self._token and (
            self._token_expires_at == 0.0 or time.time() < self._token_expires_at
        ):
            self._login_error = None
            return True
        self._token = None
        self._token_expires_at = 0.0
        session = await self._ensure_session()
        token, reason = await _login_with_reason(
            session, self.username or "", self.password or "", quota=self
        )
        self._login_error = reason
        if token:
            self._token = token
            self._token_expires_at = _decode_jwt_exp(token)
            await asyncio.to_thread(self.persist_quota_state)
            return True
        return False

    async def consumptions(
        self,
        start_date: datetime.date,
        end_date: datetime.date,
        *,
        respect_cooldown: bool = False,
    ) -> dict:
        """Fetch hourly consumption from Datadis for the given date range.

        Returns {unix_timestamp: {'value': kwh, 'reading_type': 'R'|'E'}}
        Compatible with pvpc_energy coordinator interface.
        Timestamps are local (Madrid) Unix epoch.
        Sets self.last_error for the integration's repair issues.
        """
        if not all([self.cups, self.distributor_code, self.point_type]):
            _LOGGER.error("Datadis not configured — missing cups/distributor_code/point_type")
            return {}

        # The daily quota window is not an authentication failure: reporting
        # "auth" here made Repairs ask for a new password while the stored
        # credentials were fine.
        if time.time() < self._quota_blocked_until:
            _LOGGER.debug("Datadis: daily quota window active, skipping consumption fetch")
            self.last_error = "quota"
            return {}

        if respect_cooldown and self.cooldown_remaining() > 0:
            _LOGGER.info(
                "Datadis: last fetch %.1fh ago (< %.0fh cooldown), skipping redundant request",
                (time.time() - self._last_fetch_at) / 3600.0,
                MIN_FETCH_INTERVAL_S / 3600.0,
            )
            self.last_error = None
            return {}

        if not await self._ensure_token():
            self.last_error = self._login_error or "auth"
            return {}

        params = {
            "cups": self.cups,
            "distributorCode": self.distributor_code,
            "startDate": start_date.strftime("%Y/%m"),
            "endDate": end_date.strftime("%Y/%m"),
            "measurementType": "0",  # 0 = hourly
            "pointType": str(self.point_type),
        }
        if self.authorized_nif:
            params["authorizedNif"] = self.authorized_nif

        data, status = await self._request(self._token, _URL_CONSUMPTION, params)

        # On 401 the token may have expired — refresh once (not on 429 rate-limit)
        if data is None and status == 401:
            self._token = None
            self._token_expires_at = 0.0
            if not await self._ensure_token():
                # Purge the rejected JWT from disk so it isn't reloaded on restart
                await asyncio.to_thread(self.persist_quota_state)
                self.last_error = self._login_error or "auth"
                return {}
            data, status = await self._request(self._token, _URL_CONSUMPTION, params)

        if status == 200 or status == 429:
            self._last_fetch_at = time.time()
            await asyncio.to_thread(self.persist_quota_state)

        if data is None:
            # empty-but-successful payloads parse to [] / {"timeCurve": []}
            # (legitimately empty range); a failed request is an error signal.
            if status in (401, 403):
                self.last_error = "auth"
            elif status == 429:
                self.last_error = "quota"
            else:
                # network exception (None), 5xx, non-JSON 200, or any other
                # non-retryable error status: treat as unreachable.
                self.last_error = "network"
            return {}

        if isinstance(data, list):
            records = data
        elif isinstance(data, dict) and isinstance(data.get("timeCurve"), list):
            records = data["timeCurve"]
        else:
            _LOGGER.warning(
                "Datadis consumptions: unexpected payload (%s)",
                list(data) if isinstance(data, dict) else type(data).__name__,
            )
            self.last_error = "network"
            return {}

        self.last_error = None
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

    async def close(self) -> None:
        """Close the client session if owned by this instance."""
        if self._owns_session and self._session is not None and not self._session.closed:
            await self._session.close()
        self._session = None
