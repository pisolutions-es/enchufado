"""Incremental statistics resume (MAJOR-2) on the real HA recorder fixtures.

`import_energy_data` resumes from the recorder's last statistic point instead
of rebuilding the whole history every cycle. These tests drive a full import
cycle with the upstreams stubbed and assert the seeds, the resume query and
the produced rows; a wrong seed silently corrupts two years of statistics, so
every fallback path (no last statistics, empty rows, a missing cost statistic,
the UTC/Madrid date mismatch) has its own test.
"""
import datetime
import types

import pytest

from custom_components.enchufado import coordinator as coord_mod
from custom_components.enchufado.coordinator import EnchufadoCoordinator
from custom_components.enchufado.util import madrid_timestamp

from fakes import FakeSession, use_data_path

pytestmark = pytest.mark.timeout(60)

C_STAT = coord_mod.CONSUMPTION_STATISTIC_ID
K_STAT = coord_mod.COST_STATISTIC_ID

DAY1 = datetime.date(2026, 3, 1)
DAY2 = datetime.date(2026, 3, 2)
DAY3 = datetime.date(2026, 3, 3)

# Last recorder point of the cached history: Madrid 23:00 of DAY2. Winter
# (CET) → 22:00 UTC, so the UTC and Madrid calendar dates agree.
LAST_TS = madrid_timestamp(datetime.datetime(2026, 3, 2, 23))


def _day_hours(day, value=0.5):
    """24 hourly entries {ts: {...}} for the given Madrid calendar day."""
    return {
        madrid_timestamp(datetime.datetime(day.year, day.month, day.day, hour)): {
            "value": value,
            "reading_type": "R",
        }
        for hour in range(24)
    }


@pytest.fixture
def coord(hass, tmp_path):
    """Coordinator with two full days of cached history at 0.5 kWh, 0.1 €."""
    config = {
        "datadis_user": "u",
        "datadis_password": "p",
        "cups": "CUPS",
        "distributor_code": "2",
        "point_type": 1,
        "power_high": 4.6,
        "power_low": 4.6,
        "esios_token": None,  # skip the REE fetch
    }
    coordinator = EnchufadoCoordinator(
        hass,
        types.SimpleNamespace(entry_id="resume"),
        config,
        session=FakeSession([], []),
    )
    use_data_path(coordinator, tmp_path)
    cached = {**_day_hours(DAY1, 0.5), **_day_hours(DAY2, 0.5)}
    prices = {ts: 0.1 for ts in cached}
    EnchufadoCoordinator._write_energy_file(
        coordinator.energy_file, cached, prices
    )
    return coordinator


async def run_import(coordinator, monkeypatch, last_stat=None, during=None):
    """Run import_energy_data with the recorder and the bills stubbed out."""
    ctx = {
        "get_last_statistics_args": None,
        "during_period_args": None,
        "create_args": None,
        "c_stats": None,
        "cost_stats": None,
    }
    last_stat = last_stat if last_stat is not None else {}
    during = during if during is not None else {}

    async def fake_datadis(start_date, end_date):
        # One day of fresh data starting at the requested date.
        return _day_hours(start_date, 0.25)

    def fake_get_last(*args):
        ctx["get_last_statistics_args"] = args
        return last_stat

    def fake_during(*args):
        ctx["during_period_args"] = args
        return during

    orig_create = EnchufadoCoordinator.__dict__["create_statistics"]

    def spy(last_statistic_timestamp, consumptions, prices, total_c, total_cost):
        ctx["create_args"] = (last_statistic_timestamp, total_c, total_cost)
        c_stats, cost_stats = orig_create(
            last_statistic_timestamp, consumptions, prices, total_c, total_cost
        )
        ctx["c_stats"] = c_stats
        ctx["cost_stats"] = cost_stats
        return c_stats, cost_stats

    async def no_bills(*args, **kwargs):
        return None

    async def no_repairs(*args, **kwargs):
        return None

    monkeypatch.setattr(coordinator.datadis, "consumptions", fake_datadis)
    monkeypatch.setattr(coord_mod, "get_last_statistics", fake_get_last)
    monkeypatch.setattr(coord_mod, "statistics_during_period", fake_during)
    monkeypatch.setattr(coord_mod, "async_manage_repairs", no_repairs)
    monkeypatch.setattr(coordinator, "calculate_bills", no_bills)
    monkeypatch.setattr(
        EnchufadoCoordinator, "create_statistics", staticmethod(spy)
    )

    await coordinator.import_energy_data()
    return ctx


def _resume_fixtures():
    last_stat = {C_STAT: [{"start": float(LAST_TS), "state": 0.5, "sum": 24.0}]}
    during = {
        C_STAT: [{"start": float(LAST_TS), "sum": 24.0}],
        K_STAT: [{"start": float(LAST_TS), "sum": 5.0}],
    }
    return last_stat, during


async def test_resume_inserts_only_the_missing_day(
    recorder_mock, hass, coord, monkeypatch
):
    last_stat, during = _resume_fixtures()

    ctx = await run_import(coord, monkeypatch, last_stat, during)

    consumptions, _prices = EnchufadoCoordinator._read_energy_file(coord.energy_file)
    assert len(consumptions) == 72  # 2 cached days + 1 new day
    assert madrid_timestamp(datetime.datetime(2026, 3, 3, 0)) in consumptions

    c_stats, cost_stats = ctx["c_stats"], ctx["cost_stats"]
    assert len(c_stats) == 24
    assert len(cost_stats) == 24
    # DAY3 00:00 Madrid == 03-02 23:00 UTC
    assert c_stats[0]["start"] == datetime.datetime(
        2026, 3, 2, 23, 0, tzinfo=datetime.timezone.utc
    )
    assert c_stats[0]["sum"] == pytest.approx(24.0 + 0.25)
    assert c_stats[-1]["sum"] == pytest.approx(24.0 + 24 * 0.25)
    assert cost_stats[-1]["sum"] == pytest.approx(5.0)  # new day has no prices


async def test_resume_seeds_from_recorder_totals(
    recorder_mock, hass, coord, monkeypatch
):
    last_stat, during = _resume_fixtures()

    ctx = await run_import(coord, monkeypatch, last_stat, during)

    assert ctx["create_args"] == (float(LAST_TS), 24.0, 5.0)


async def test_float_epoch_start_from_recorder(recorder_mock, hass, coord, monkeypatch):
    """The recorder contract: `start` is a float epoch — resume handles it."""
    last_stat, during = _resume_fixtures()
    assert isinstance(LAST_TS, int)

    ctx = await run_import(coord, monkeypatch, last_stat, during)

    # get_last_statistics was asked for the consumption statistic only.
    _hass, limit, stat_id, _types, metrics = ctx["get_last_statistics_args"]
    assert stat_id == C_STAT
    assert limit == 1
    assert metrics == set()
    # statistics_during_period received the float epoch as a UTC datetime.
    (_h, start, _none, ids, _period, _m, _sel) = ctx["during_period_args"]
    assert start == datetime.datetime.fromtimestamp(float(LAST_TS), datetime.UTC)
    assert ids == {C_STAT, K_STAT}


async def test_resume_query_covers_both_statistics(
    recorder_mock, hass, coord, monkeypatch
):
    last_stat, during = _resume_fixtures()

    ctx = await run_import(coord, monkeypatch, last_stat, during)

    (_h, _start, _none, ids, _period, _m, _sel) = ctx["during_period_args"]
    assert ids == {C_STAT, K_STAT}


async def test_no_last_statistics_rebuilds_from_scratch(
    recorder_mock, hass, coord, monkeypatch
):
    """get_last_statistics → {} → full rebuild, no during_period query."""
    ctx = await run_import(coord, monkeypatch, last_stat={}, during={})

    assert ctx["during_period_args"] is None  # resume query never ran
    assert ctx["create_args"] == (0, 0, 0)

    # Rows must cover the whole cached history with totals from zero.
    c_stats = ctx["c_stats"]
    assert len(c_stats) == 72  # 2 cached days + 1 new day
    assert c_stats[0]["sum"] == pytest.approx(0.5)
    # 48 cached hours @0.5 + 24 new hours @0.25
    assert c_stats[-1]["sum"] == pytest.approx(48 * 0.5 + 24 * 0.25)


async def test_empty_last_statistic_rows_rebuild(
    recorder_mock, hass, coord, monkeypatch
):
    """Recorder knows the id but returns an empty row list."""
    ctx = await run_import(coord, monkeypatch, last_stat={C_STAT: []}, during={})

    assert ctx["during_period_args"] is None
    assert ctx["create_args"] == (0, 0, 0)


async def test_missing_during_period_rows_rebuild(
    recorder_mock, hass, coord, monkeypatch
):
    """Resume point exists but statistics_during_period returns nothing."""
    last_stat = {C_STAT: [{"start": float(LAST_TS), "sum": 24.0}]}

    ctx = await run_import(coord, monkeypatch, last_stat, during={})

    # The resume read found no rows → fall back to the full rebuild.
    assert ctx["create_args"] == (0, 0, 0)


async def test_missing_cost_statistic_rebuild(
    recorder_mock, hass, coord, monkeypatch
):
    """Only the consumption statistic comes back → no resume."""
    last_stat = {C_STAT: [{"start": float(LAST_TS), "sum": 24.0}]}
    during = {C_STAT: [{"start": float(LAST_TS), "sum": 24.0}]}  # cost missing

    ctx = await run_import(coord, monkeypatch, last_stat, during)

    assert ctx["create_args"] == (0, 0, 0)


async def test_utc_madrid_date_mismatch_rebuilds(
    recorder_mock, hass, coord, monkeypatch
):
    """Off-by-one magnet: the recorder's last hour lands on the previous UTC date.

    Cached history ends at Madrid 00:00 (its epoch is 23:00 UTC the previous
    day). The UTC-derived comparison date disagrees with the Madrid-local
    date → the safe full-rebuild path must run, never a silent resume with a
    wrong seed.
    """
    single_ts = madrid_timestamp(datetime.datetime(2026, 3, 2, 0))
    merged = {single_ts: {"value": 0.5, "reading_type": "R"}}
    merged.update(_day_hours(DAY3, 0.25))
    EnchufadoCoordinator._write_energy_file(coord.energy_file, merged, {})

    last_stat = {C_STAT: [{"start": float(single_ts), "sum": 0.5}]}
    during = {
        C_STAT: [{"start": float(single_ts), "sum": 0.5}],
        K_STAT: [{"start": float(single_ts), "sum": 0.05}],
    }

    ctx = await run_import(coord, monkeypatch, last_stat, during)

    # 2026-03-01 23:00 UTC has UTC-date 03-01 but Madrid-date 03-02:
    # mismatch → full rebuild with zero seeds.
    assert ctx["create_args"] == (0, 0, 0)
