"""Unit tests for coordinator helpers: CSV persistence, statistics, periods."""
import datetime

import pytest

from custom_components.enchufado.coordinator import EnchufadoCoordinator as C
from custom_components.enchufado.util import MADRID_TZ, madrid_timestamp


class ExecutorStub:
    """Minimal hass stand-in exposing async_add_executor_job."""

    def __init__(self):
        self.loop_called = 0

    async def async_add_executor_job(self, func, *args):
        self.loop_called += 1
        return func(*args)


def ts(d: datetime.date, hour: int) -> int:
    return madrid_timestamp(datetime.datetime(d.year, d.month, d.day, hour))


# ------------------------------------------------------------------ energy CSV

async def test_energy_file_roundtrip(tmp_path):
    path = str(tmp_path / "energy_data.csv")
    d = datetime.date(2026, 3, 10)
    consumptions = {ts(d, h): {"value": 0.25, "reading_type": "R"} for h in range(24)}
    prices = {ts(d, h): 0.12345 for h in range(24)}
    hass = ExecutorStub()
    await C.save_energy_data(hass, path, consumptions, prices)
    loaded_c, loaded_p = await C.load_energy_data(hass, path)
    assert loaded_c == consumptions
    assert loaded_p == prices


async def test_energy_file_legacy_format_without_reading_type(tmp_path):
    """Files written before reading_type existed must still parse."""
    path = tmp_path / "energy_data.csv"
    d = datetime.date(2026, 1, 5)
    t = ts(d, 3)
    path.write_text(f"date,timestamp,consumption,price\n05/01/2026 03,{t},0.5,0.1\n")
    hass = ExecutorStub()
    consumptions, prices = await C.load_energy_data(hass, str(path))
    assert consumptions[t] == {"value": 0.5, "reading_type": ""}
    assert prices[t] == 0.1


async def test_energy_file_skips_empty_and_dash_fields(tmp_path):
    path = tmp_path / "energy_data.csv"
    t1, t2 = 1767229200, 1767232800
    path.write_text(
        "date,timestamp,consumption,price,reading_type\n"
        f"x,{t1},,-,R\n"
        f"x,{t2},-,0.2,E\n"
    )
    hass = ExecutorStub()
    consumptions, prices = await C.load_energy_data(hass, str(path))
    assert t1 not in consumptions and t1 not in prices
    assert t2 not in consumptions
    assert prices[t2] == 0.2


# ------------------------------------------------------------------ statistics

def test_create_statistics_sums_and_states():
    d = datetime.date(2026, 5, 4)
    consumptions = {ts(d, h): {"value": 1.0, "reading_type": "R"} for h in range(24)}
    prices = {ts(d, h): 0.1 for h in range(24)}
    c_stats, cost_stats = C.create_statistics(0, consumptions, prices, 0, 0)
    assert len(c_stats) == 24
    # running sum (StatisticData is a TypedDict → plain dicts)
    assert c_stats[-1]["sum"] == pytest.approx(24.0)
    assert cost_stats[-1]["sum"] == pytest.approx(2.4)
    # day state resets at midnight Madrid
    midnight_idx = next(
        i for i, s in enumerate(c_stats)
        if s["start"].astimezone(MADRID_TZ).hour == 0
    )
    assert c_stats[midnight_idx]["state"] == pytest.approx(1.0)


def test_create_statistics_negative_prices_supported():
    d = datetime.date(2026, 5, 4)
    consumptions = {ts(d, h): {"value": 2.0, "reading_type": "R"} for h in range(24)}
    prices = {ts(d, h): (-0.05 if h < 6 else 0.1) for h in range(24)}
    _, cost_stats = C.create_statistics(0, consumptions, prices, 0, 0)
    assert cost_stats[0]["sum"] < 0  # negative-price hours reduce the running cost


def test_create_statistics_from_offset_and_totals():
    d = datetime.date(2026, 5, 4)
    consumptions = {ts(d, h): {"value": 1.0, "reading_type": "R"} for h in range(24)}
    prices = {ts(d, h): 0.2 for h in range(24)}
    start_ts = ts(d, 12)
    c_stats, cost_stats = C.create_statistics(start_ts, consumptions, prices, 100.0, 10.0)
    assert len(c_stats) == 11  # resumes at the hour AFTER the last recorded one
    assert c_stats[0]["sum"] == pytest.approx(101.0)
    assert cost_stats[-1]["sum"] == pytest.approx(10.0 + 11 * 0.2)


# ------------------------------------------------------------------ periods

def test_generate_monthly_periods_boundaries():
    periods = C.generate_monthly_periods(
        datetime.date(2025, 11, 15), datetime.date(2026, 2, 10), 4.6, 3.3
    )
    assert [p["start_date"] for p in periods] == [
        datetime.date(2025, 11, 1),
        datetime.date(2025, 12, 1),
        datetime.date(2026, 1, 1),
        datetime.date(2026, 2, 1),
    ]
    assert periods[1]["end_date"] == datetime.date(2025, 12, 31)  # year rollover
    assert periods[-1]["end_date"] == datetime.date(2026, 2, 10)  # clipped to end
    assert periods[0]["power_high"] == 4.6 and periods[0]["power_low"] == 3.3


def test_billing_periods_csv_roundtrip(tmp_path):
    path = str(tmp_path / "billing_periods.csv")
    periods = [
        {
            "start_date": datetime.date(2026, 1, 1),
            "end_date": datetime.date(2026, 1, 31),
            "power_high": 4.6,
            "power_low": 4.6,
            "total_cost": 54.32,
            "total_consumption": 200.0,
            "power_cost": 10.0,
            "energy_cost": 40.0,
            "rent_cost": 2.0,
            "tax_cost": 2.32,
        },
        {
            "start_date": datetime.date(2026, 2, 1),
            "end_date": datetime.date(2026, 2, 28),
            "power_high": 4.6,
            "power_low": 4.6,
        },
    ]
    C.save_billing_periods(path, periods)
    loaded = C.load_billing_periods(path)
    assert loaded[0]["total_cost"] == pytest.approx(54.32)
    assert loaded[0]["start_date"] == datetime.date(2026, 1, 1)
    assert loaded[1]["total_cost"] == ""  # empty cell kept as "" → treated as uncalled


def test_load_billing_periods_skips_bad_rows(tmp_path, caplog):
    path = tmp_path / "billing_periods.csv"
    path.write_text(
        "start_date,end_date,power_high,power_low,total_cost,total_consumption,"
        "power_cost,energy_cost,rent_cost,tax_cost\n"
        "garbage,line,here,x,x,x,x,x,x,x\n"
        "2026-01-01,2026-01-31,4.6,4.6,,,,,,\n"
    )
    periods = C.load_billing_periods(str(path))
    assert len(periods) == 1
    assert periods[0]["start_date"] == datetime.date(2026, 1, 1)


# ------------------------------------------------------------------ timestamps

def test_madrid_timestamp_independent_of_host_tz():
    # Naive datetime interpreted as Madrid time, matching zoneinfo rules.
    t = madrid_timestamp(datetime.datetime(2026, 7, 1, 12))
    assert datetime.datetime.fromtimestamp(t, MADRID_TZ).hour == 12
    d = datetime.date(2026, 1, 1)
    assert datetime.datetime.fromtimestamp(madrid_timestamp(d), MADRID_TZ).hour == 0


def test_madrid_day_hours_handles_dst_days():
    from custom_components.enchufado.util import madrid_day_hours

    assert madrid_day_hours(datetime.date(2026, 3, 10)) == 24
    assert madrid_day_hours(datetime.date(2026, 3, 29)) == 23
    assert madrid_day_hours(datetime.date(2026, 10, 25)) == 25


# ------------------------------------------------------------------ get_bill boundary

async def test_get_bill_end_boundary_handles_23_and_25_hour_days(
    monkeypatch, tmp_path
):
    import types

    from custom_components.enchufado import coordinator as coord_mod
    from custom_components.enchufado.coordinator import EnchufadoCoordinator
    from fakes import FakeSession, use_data_path

    captured = {}

    async def fake_bill(session, period, cups, consumptions, zip_code):
        captured["consumptions"] = consumptions
        return period, None

    monkeypatch.setattr(coord_mod, "calculate_bill", fake_bill)

    class HassStub:
        config = types.SimpleNamespace(path=lambda *_a: str(tmp_path))

        async def async_add_executor_job(self, fn, *args):
            return fn(*args)

    config = {
        "datadis_user": "u",
        "datadis_password": "p",
        "cups": "CUPS",
        "distributor_code": "2",
        "point_type": 1,
        "power_high": 4.6,
        "power_low": 4.6,
        "zip_code": "28001",
        "esios_token": None,
    }
    coord = EnchufadoCoordinator(
        HassStub(), types.SimpleNamespace(entry_id="e"), config, session=FakeSession([], [])
    )
    use_data_path(coord, tmp_path)

    # Spring-forward: 2026-03-29 has 23 hours. Next day 00:00 must not leak in.
    spring = datetime.date(2026, 3, 29)
    spring_start = madrid_timestamp(spring)
    spring_consumptions = {
        spring_start + i * 3600: {"value": 1.0, "reading_type": "R"}
        for i in range(23)
    }
    spring_consumptions[spring_start + 23 * 3600] = {"value": 9.0, "reading_type": "R"}
    await coord.get_bill(
        {"start_date": spring, "end_date": spring, "power_high": 4.6, "power_low": 4.6},
        spring_consumptions,
    )
    assert len(captured["consumptions"]) == 23
    assert spring_start + 23 * 3600 not in captured["consumptions"]

    # Fall-back: 2026-10-25 has 25 hours. The 25th hour must be included.
    fall = datetime.date(2026, 10, 25)
    fall_start = madrid_timestamp(fall)
    fall_consumptions = {
        fall_start + i * 3600: {"value": 1.0, "reading_type": "R"}
        for i in range(25)
    }
    await coord.get_bill(
        {"start_date": fall, "end_date": fall, "power_high": 4.6, "power_low": 4.6},
        fall_consumptions,
    )
    assert len(captured["consumptions"]) == 25


# ------------------------------------------------------------------ billing periods refresh

def _coord_with_data_dir(tmp_path):
    import types

    from custom_components.enchufado.coordinator import EnchufadoCoordinator
    from fakes import FakeSession, use_data_path

    class HassStub:
        config = types.SimpleNamespace(path=lambda *_a: str(tmp_path))

        async def async_add_executor_job(self, fn, *args):
            return fn(*args)

    config = {
        "datadis_user": "u",
        "datadis_password": "p",
        "cups": "CUPS",
        "distributor_code": "2",
        "point_type": 1,
        "power_high": 4.6,
        "power_low": 4.6,
        "zip_code": "28001",
        "esios_token": None,
    }
    coord = EnchufadoCoordinator(
        HassStub(), types.SimpleNamespace(entry_id="e"), config, session=FakeSession([], [])
    )
    use_data_path(coord, tmp_path)
    return coord


def _stored_period(start, end, cost=50.0):
    return {
        "start_date": start,
        "end_date": end,
        "power_high": 4.6,
        "power_low": 4.6,
        "total_cost": cost,
        "total_consumption": 100.0,
        "power_cost": 10.0,
        "energy_cost": 30.0,
        "rent_cost": 1.0,
        "tax_cost": 9.0,
    }


async def test_closed_month_is_extended_and_repriced_when_data_grows(tmp_path):
    """The previous month used to stay frozen at its last 'current month'
    end date (today-2), silently leaving its last days out of the bill."""
    from custom_components.enchufado import coordinator as coord_mod
    from custom_components.enchufado.coordinator import EnchufadoCoordinator

    coord = _coord_with_data_dir(tmp_path)
    EnchufadoCoordinator.save_billing_periods(
        coord.billing_periods_file,
        [_stored_period(datetime.date(2026, 3, 1), datetime.date(2026, 3, 29))],
    )
    consumptions = {
        madrid_timestamp(datetime.datetime(2026, 3, 1, 12)): {"value": 0.5, "reading_type": "R"},
        madrid_timestamp(datetime.datetime(2026, 3, 31, 12)): {"value": 0.5, "reading_type": "R"},
    }

    periods = await coord.get_billing_periods(consumptions)

    assert len(periods) == 1
    assert periods[0]["end_date"] == datetime.date(2026, 3, 31)
    assert "total_cost" not in periods[0]
    assert "total_consumption" not in periods[0]


async def test_period_with_current_end_date_keeps_its_cost(tmp_path):
    from custom_components.enchufado.coordinator import EnchufadoCoordinator

    coord = _coord_with_data_dir(tmp_path)
    EnchufadoCoordinator.save_billing_periods(
        coord.billing_periods_file,
        [_stored_period(datetime.date(2026, 3, 1), datetime.date(2026, 3, 31))],
    )
    consumptions = {
        madrid_timestamp(datetime.datetime(2026, 3, 1, 12)): {"value": 0.5, "reading_type": "R"},
        madrid_timestamp(datetime.datetime(2026, 3, 31, 12)): {"value": 0.5, "reading_type": "R"},
    }

    periods = await coord.get_billing_periods(consumptions)

    assert periods[0]["end_date"] == datetime.date(2026, 3, 31)
    assert periods[0]["total_cost"] == 50.0


async def test_current_month_cost_survives_when_the_range_did_not_grow(
    tmp_path, monkeypatch
):
    from custom_components.enchufado import coordinator as coord_mod
    from custom_components.enchufado.coordinator import EnchufadoCoordinator

    monkeypatch.setattr(coord_mod, "madrid_today", lambda: datetime.date(2026, 4, 10))
    coord = _coord_with_data_dir(tmp_path)
    EnchufadoCoordinator.save_billing_periods(
        coord.billing_periods_file,
        [
            _stored_period(datetime.date(2026, 3, 1), datetime.date(2026, 3, 31)),
            _stored_period(datetime.date(2026, 4, 1), datetime.date(2026, 4, 10), cost=20.0),
        ],
    )
    consumptions = {
        madrid_timestamp(datetime.datetime(2026, 3, 1, 12)): {"value": 0.5, "reading_type": "R"},
        madrid_timestamp(datetime.datetime(2026, 4, 10, 12)): {"value": 0.5, "reading_type": "R"},
    }

    periods = await coord.get_billing_periods(consumptions)

    by_start = {p["start_date"]: p for p in periods}
    assert by_start[datetime.date(2026, 4, 1)]["total_cost"] == 20.0
    assert by_start[datetime.date(2026, 3, 1)]["total_cost"] == 50.0
