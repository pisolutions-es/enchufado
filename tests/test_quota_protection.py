"""Tests for v1.4.0-fork Datadis quota protection and mid-history truncation fix."""
from __future__ import annotations

import datetime
import json
import os
import time

import pytest

from custom_components.enchufado import datadis
from custom_components.enchufado.coordinator import EnchufadoCoordinator
from custom_components.enchufado.datadis import Datadis
from custom_components.enchufado.util import madrid_timestamp

from fakes import FakeResponse, install_fake_session, route


@pytest.fixture(autouse=True)
def no_datadis_sleep(monkeypatch):
    async def no_sleep(_seconds):
        return None

    monkeypatch.setattr(datadis, "_sleep", no_sleep)


async def test_bare_429_fails_fast_on_first_attempt_and_locks_quota(monkeypatch, tmp_path):
    """A bare 429 (no Retry-After) must NOT fire 3 extra doomed retries."""
    fake = install_fake_session(
        monkeypatch,
        [route("GET", r"get-consumption-data", FakeResponse(429, text="quota"))],
    )
    client = Datadis(None, str(tmp_path), "u", "p", "ES0021", "8", 5, session=fake["session"])
    client._token = "tok"

    d = datetime.date(2026, 12, 24)
    assert await client.consumptions(d, d) == {}
    gets = [c for c in fake["calls"] if c["method"] == "GET"]
    assert len(gets) == 1
    assert client.last_error == "quota"
    assert client.quota_blocked_until() > time.time()


async def test_login_bare_429_fails_fast_and_locks_quota(monkeypatch, tmp_path):
    """A bare 429 on /login must fail fast (1 POST) and lock daily quota."""
    fake = install_fake_session(
        monkeypatch,
        [route("POST", r"nikola-auth/tokens", FakeResponse(429, text="quota"))],
    )
    client = Datadis(None, str(tmp_path), "u", "p", "ES0021", "8", 5, session=fake["session"])
    d = datetime.date(2026, 12, 24)
    assert await client.consumptions(d, d) == {}
    posts = [c for c in fake["calls"] if c["method"] == "POST"]
    assert len(posts) == 1
    assert client.last_error == "quota"
    assert client.quota_blocked_until() > time.time()


async def test_jwt_token_persisted_and_reused_across_restarts(monkeypatch, tmp_path):
    """A valid Datadis token persists to disk and avoids re-login on restart."""
    fake = install_fake_session(
        monkeypatch,
        [
            route("POST", r"nikola-auth/tokens", FakeResponse(200, text="cached-jwt-token")),
            route("GET", r"get-consumption-data", FakeResponse(200, json_data=[])),
        ],
    )
    d = datetime.date(2026, 12, 24)
    c1 = Datadis(None, str(tmp_path), "u", "p", "ES0021", "8", 5, session=fake["session"])
    await c1.consumptions(d, d)
    posts_after_first = len([c for c in fake["calls"] if c["method"] == "POST"])
    assert posts_after_first == 1

    # Simulate HA restart: brand-new Datadis instance loads persisted state
    c2 = Datadis(None, str(tmp_path), "u", "p", "ES0021", "8", 5, session=fake["session"])
    c2.load_quota_state()
    await c2.consumptions(d, d, respect_cooldown=False)
    posts_after_second = len([c for c in fake["calls"] if c["method"] == "POST"])
    assert posts_after_second == 1  # NO second login!
    # File permissions must be 0600
    mode = os.stat(tmp_path / "datadis_quota_state.json").st_mode & 0o777
    assert mode == 0o600


async def test_non_forced_cooldown_skips_redundant_startup_fetches(monkeypatch, tmp_path):
    """Repeated non-forced fetches within 12h must send 0 Datadis calls."""
    fake = install_fake_session(
        monkeypatch,
        [route("GET", r"get-consumption-data", FakeResponse(200, json_data=[]))],
    )
    d = datetime.date(2026, 12, 24)
    c1 = Datadis(None, str(tmp_path), "u", "p", "ES0021", "8", 5, session=fake["session"])
    c1._token = "tok"
    await c1.consumptions(d, d, respect_cooldown=True)
    assert len([c for c in fake["calls"] if c["method"] == "GET"]) == 1
    assert c1.last_fetch_at() > 0
    assert c1.cooldown_remaining() > 0

    # Restarted instance within 12h cooldown skips HTTP completely
    c2 = Datadis(None, str(tmp_path), "u", "p", "ES0021", "8", 5, session=fake["session"])
    c2.load_quota_state()
    assert await c2.consumptions(d, d, respect_cooldown=True) == {}
    assert len([c for c in fake["calls"] if c["method"] == "GET"]) == 1
    assert c2.last_error is None


def test_old_incomplete_day_does_not_truncate_months_of_history(tmp_path):
    """A single missing hour from months ago must NOT drop all later days."""
    csv_path = tmp_path / "energy_data.csv"
    today = datetime.date.today()
    old_day = today - datetime.timedelta(days=40)
    recent_day = today - datetime.timedelta(days=3)

    lines = ["date,timestamp,consumption,price,reading_type\n"]
    # Old day with ONLY 20 hours (always incomplete even on 23h DST days)
    base_old = madrid_timestamp(old_day)
    for h in range(20):
        lines.append(f"01/01/2026 {h:02d},{base_old + h * 3600},0.5,0.10,R\n")
    # Recent complete day (24 hours)
    base_rec = madrid_timestamp(recent_day)
    for h in range(24):
        lines.append(f"01/01/2026 {h:02d},{base_rec + h * 3600},0.6,0.12,R\n")
    csv_path.write_text("".join(lines), encoding="utf-8")

    start_date = today - datetime.timedelta(days=60)
    consumptions, _ = EnchufadoCoordinator._read_energy_file(str(csv_path), start_date)
    # Recent day MUST survive instead of being truncated by the 40-day-old gap!
    assert base_rec in consumptions
    assert len(consumptions) == 20 + 24


def test_load_quota_state_restores_quota_last_error(tmp_path):
    """Restoring an active quota block after restart must preserve last_error='quota'."""
    c1 = Datadis(None, str(tmp_path), "u", "p", "ES0021", "8", 5)
    c1.set_quota_blocked_until(time.time() + 3600)
    c1.persist_quota_state()

    c2 = Datadis(None, str(tmp_path), "u", "p", "ES0021", "8", 5)
    c2.load_quota_state()
    assert c2.last_error == "quota"
