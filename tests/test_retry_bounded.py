"""CRITICAL-1 regression tests: Retry-After retries must be bounded.

Before the fix, a server that kept answering 429/5xx WITH a Retry-After
header made `_request`/`async_login` loop forever (the header branch never
checked the attempt count), wedging the import task and the import_running
guard until an HA restart.
"""
import datetime

import pytest

from custom_components.enchufado import datadis
from custom_components.enchufado.datadis import Datadis, _retry_delay, async_login

from fakes import FakeResponse, install_fake_session, route


@pytest.fixture(autouse=True)
def no_datadis_sleep(monkeypatch):
    async def no_sleep(_seconds):
        return None

    monkeypatch.setattr(datadis, "_sleep", no_sleep)


def test_retry_after_is_capped_by_attempt_budget():
    # The Retry-After branch must honor _MAX_RETRIES like the backoff branch.
    assert _retry_delay(0, "60") == 60.0
    assert _retry_delay(1, "86400") == 3600.0  # clamped to 1 h
    assert _retry_delay(datadis._MAX_RETRIES, "60") is None
    assert _retry_delay(datadis._MAX_RETRIES + 5, "60") is None


def test_backoff_branch_still_capped():
    assert _retry_delay(datadis._MAX_RETRIES, None) is None
    delay = _retry_delay(0, None)
    assert 0.5 <= delay <= 1.5


async def test_request_with_persistent_429_plus_retry_after_terminates(monkeypatch):
    """A 429 that always carries Retry-After must return after a bounded
    number of calls (not loop until the 1 h clamp elapses) and surface the
    quota signal so a repair issue is raised instead of a wedged import."""
    fake = install_fake_session(
        monkeypatch,
        [route("GET", r"get-consumption-data", lambda **_: FakeResponse(
            429, text="quota", headers={"Retry-After": "60"}))],
    )
    client = Datadis(None, "", "user", "pass", "ES-CUPS", "2", 1, session=fake["session"])
    client._token = "tok"

    d = datetime.date(2026, 3, 1)
    result = await client.consumptions(d, d)

    assert result == {}
    assert client.last_error == "quota"
    # 429 with Retry-After is bounded tightly to _MAX_429_RETRIES (1 retry = 2 calls max)
    assert len([c for c in fake["calls"] if c["method"] == "GET"]) == datadis._MAX_429_RETRIES + 1


async def test_persistent_429_with_retry_after_does_not_lock_the_daily_quota(
    monkeypatch,
):
    """Retry-After is a transient rate limit: only a bare repeated 429 means
    the daily quota is exhausted and should short-circuit until midnight."""
    fake = install_fake_session(
        monkeypatch,
        [route("GET", r"get-consumption-data", lambda **_: FakeResponse(
            429, text="slow down", headers={"Retry-After": "60"}))],
    )
    client = Datadis(None, "", "user", "pass", "ES-CUPS", "2", 1, session=fake["session"])
    client._token = "tok"

    d = datetime.date(2026, 3, 1)
    assert await client.consumptions(d, d) == {}

    assert client.last_error == "quota"
    assert client.quota_blocked_until() == 0.0


async def test_request_with_persistent_500_plus_retry_after_terminates(monkeypatch):
    fake = install_fake_session(
        monkeypatch,
        [route("GET", r"get-consumption-data", lambda **_: FakeResponse(
            503, text="boom", headers={"Retry-After": "30"}))],
    )
    client = Datadis(None, "", "user", "pass", "ES-CUPS", "2", 1, session=fake["session"])
    client._token = "tok"

    d = datetime.date(2026, 3, 1)
    result = await client.consumptions(d, d)

    assert result == {}
    assert client.last_error == "network"
    assert len([c for c in fake["calls"] if c["method"] == "GET"]) == datadis._MAX_RETRIES + 1


async def test_login_with_persistent_429_plus_retry_after_terminates(monkeypatch):
    fake = install_fake_session(
        monkeypatch,
        [route("POST", r"nikola-auth/tokens", lambda **_: FakeResponse(
            429, text="slow down", headers={"Retry-After": "60"}))],
    )

    token = await async_login(fake["session"], "user", "pass")

    assert token is None
    posts = [c for c in fake["calls"] if c["method"] == "POST"]
    assert len(posts) == datadis._MAX_429_RETRIES + 1
