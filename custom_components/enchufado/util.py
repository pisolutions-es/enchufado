"""Shared helpers for Enchufado integration."""
import datetime
import re
from zoneinfo import ZoneInfo

MADRID_TZ = ZoneInfo("Europe/Madrid")


def redact_url(text: object) -> str:
    """Strip query strings from URLs embedded in error/exception text.

    aiohttp puts the full request URL in ClientError messages; Datadis carries
    the CUPS and the authorized NIF in its query string and CNMC the zip code.
    Those messages land in HA logs that users paste into public issues.
    """
    return re.sub(r"\?[^\s'\"]*", "?<redacted>", str(text))


def madrid_today() -> datetime.date:
    """Today's calendar date in peninsular Spain.

    `datetime.date.today()` uses the host timezone, which on UTC-configured
    hosts disagrees with Madrid for the last/first hours of the day and can
    shift import windows and billing-period boundaries by a day.
    """
    return datetime.datetime.now(MADRID_TZ).date()


def mask_cups(cups: str) -> str:
    """Partially mask a CUPS so logs stay useful without leaking the full ID.

    A CUPS identifies a supply point and is personal data; HA logs are often
    pasted into public issues, so only the distributor prefix and the last
    four characters are kept.
    """
    if not cups:
        return "<none>"
    if len(cups) <= 10:
        return "***"
    return f"{cups[:6]}***{cups[-4:]}"


def madrid_timestamp(value: datetime.date) -> int:
    """Convert a naive date/datetime representing Europe/Madrid local time to a Unix timestamp.

    time.mktime() interprets a naive timetuple in the host machine's system timezone,
    not Europe/Madrid specifically. On a host configured with a different timezone
    (common on cloud VMs, NAS or Docker installs that default to UTC), that silently
    shifts every consumption/price record into the wrong hour.
    """
    if isinstance(value, datetime.datetime) and value.tzinfo is not None:
        return int(value.timestamp())
    if not isinstance(value, datetime.datetime):
        value = datetime.datetime.combine(value, datetime.time())
    return int(value.replace(tzinfo=MADRID_TZ).timestamp())


def madrid_day_hours(day: datetime.date) -> int:
    """Number of real hours in a Madrid calendar day (23, 24 or 25 with DST)."""
    start = madrid_timestamp(day)
    end = madrid_timestamp(day + datetime.timedelta(days=1))
    return (end - start) // 3600
