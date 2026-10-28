"""Late PVPC prices must repair cost statistics that were published as 0 €.

When ESIOS is down (or the token is added later), consumption hours get
published with price 0.0. The next cycle only adds the new prices, and the
incremental resume path starts *after* the last recorded hour, so those cost
rows were never recomputed. The coordinator must detect prices backfilled for
already-published hours and rebuild the series.
"""
import datetime
import types

import pytest

from custom_components.enchufado import coordinator as coord_mod
from custom_components.enchufado.coordinator import EnchufadoCoordinator as C
from custom_components.enchufado.util import madrid_timestamp

from fakes import FakeSession, fake_recorder_hass_data, use_data_path

pytestmark = pytest.mark.timeout(60)

C_STAT = coord_mod.CONSUMPTION_STATISTIC_ID
K_STAT = coord_mod.COST_STATISTIC_ID

DAY1 = datetime.date(2026, 3, 1)
DAY2 = datetime.date(2026, 3, 2)
DAY3 = datetime.date(2026, 3, 3)


class FakeHass:
    """Executor jobs run inline; recorder helpers resolve to a fake instance."""

    def __init__(self, path):
        self.config = types.SimpleNamespace(path=lambda *_a: path)
        self.external_stats = []
        self.data = fake_recorder_hass_data(self)

    async def async_add_executor_job(self, fn, *args):
        return fn(*args)


def _day(day, value=0.5):
    return {
        madrid_timestamp(datetime.datetime(day.year, day.month, day.day, hour)): {
            "value": value,
            "reading_type": "R",
        }
        for hour in range(24)
    }


def _prices(day, price=0.1):
    return {
        madrid_timestamp(datetime.datetime(day.year, day.month, day.day, hour)): price
        for hour in range(24)
    }


def _last_ts():
    """Last published hour: Madrid 23:00 of DAY2 (winter → 22:00 UTC)."""
    return madrid_timestamp(datetime.datetime(DAY2.year, DAY2.month, DAY2.day, 23))


def _prepare(tmp_path, consumptions):
    hass = FakeHass(str(tmp_path))
    config = {
        "datadis_user": "u",
        "datadis_password": "p",
        "cups": "CUPS",
        "distributor_code": "2",
        "point_type": 1,
        "esios_token": "tok",
    }
    entry = types.SimpleNamespace(entry_id="test_entry")
    coord = C(hass, entry, config, session=FakeSession([], []))
    use_data_path(coord, tmp_path)
    C._write_energy_file(coord.energy_file, consumptions, {})
    return hass, coord


def _stub_cycle(monkeypatch, hass, coord, prices_update):
    """Stub everything import_energy_data touches except the stats decision."""
    calls = {"create_args": None}

    async def fake_datadis(*_a, **_k):
        return {}

    async def fake_get_data(_getter, _start, _end, data, _days, _force=False):
        data.update(prices_update)

    async def fake_periods(_consumptions):
        return []

    async def fake_bills(*_a, **_k):
        return None

    async def fake_repairs(*_a, **_k):
        return None

    def fake_last_stat(*_a):
        return {C_STAT: [{"start": float(_last_ts()), "state": 0.5, "sum": 24.0}]}

    def fake_during(*_a):
        return {
            C_STAT: [{"start": float(_last_ts()), "sum": 24.0}],
            K_STAT: [{"start": float(_last_ts()), "sum": 0.0}],
        }

    orig_create = C.__dict__["create_statistics"]

    def spy(last_ts, consumptions, prices, total_c, total_cost):
        calls["create_args"] = (last_ts, total_c, total_cost)
        return orig_create(last_ts, consumptions, prices, total_c, total_cost)

    monkeypatch.setattr(coord.datadis, "consumptions", fake_datadis)
    monkeypatch.setattr(C, "get_data", staticmethod(fake_get_data))
    monkeypatch.setattr(coord, "get_billing_periods", fake_periods)
    monkeypatch.setattr(coord, "calculate_bills", fake_bills)
    monkeypatch.setattr(C, "create_statistics", staticmethod(spy))
    monkeypatch.setattr(coord_mod, "async_manage_repairs", fake_repairs)
    monkeypatch.setattr(coord_mod, "get_last_statistics", fake_last_stat)
    monkeypatch.setattr(coord_mod, "statistics_during_period", fake_during)
    monkeypatch.setattr(
        coord_mod,
        "async_add_external_statistics",
        lambda _hass, _meta, stats: hass.external_stats.append(stats),
    )
    return calls


async def test_late_prices_trigger_full_rebuild(monkeypatch, tmp_path):
    """Prices for hours already published must force a rebuild from zero."""
    consumptions = {**_day(DAY1), **_day(DAY2)}
    hass, coord = _prepare(tmp_path, consumptions)
    # ESIOS now returns prices for the SAME hours that were published at 0 €.
    calls = _stub_cycle(monkeypatch, hass, coord, _prices(DAY1) | _prices(DAY2))

    await coord.import_energy_data()

    assert calls["create_args"] == (0, 0, 0), "cost rows were not rebuilt"


async def test_prices_only_for_new_hours_resume_incrementally(monkeypatch, tmp_path):
    """Prices strictly after the last published hour keep the resume path."""
    consumptions = {**_day(DAY1), **_day(DAY2)}
    hass, coord = _prepare(tmp_path, consumptions)
    calls = _stub_cycle(monkeypatch, hass, coord, _prices(DAY3))

    await coord.import_energy_data()

    assert calls["create_args"] is not None
    assert calls["create_args"][0] == _last_ts(), "resume point was not reused"
