"""Tests for v1.4.0-fork Spanish 2.0TD tariff engine, live PVPC, and monthly analytics."""
from __future__ import annotations

import datetime

import pytest

from custom_components.enchufado.coordinator import EnchufadoCoordinator
from custom_components.enchufado.util import MADRID_TZ, madrid_timestamp

from fakes import FakeResponse, install_fake_session, route


def test_tariff_period_weekday_weekend_and_holidays():
    from custom_components.enchufado.tariff import tariff_period

    # Wednesday 2026-12-23 (normal weekday)
    assert tariff_period(datetime.datetime(2026, 12, 23, 3, 0, tzinfo=MADRID_TZ)) == "p3"
    assert tariff_period(datetime.datetime(2026, 12, 23, 8, 30, tzinfo=MADRID_TZ)) == "p2"
    assert tariff_period(datetime.datetime(2026, 12, 23, 11, 0, tzinfo=MADRID_TZ)) == "p1"
    assert tariff_period(datetime.datetime(2026, 12, 23, 15, 0, tzinfo=MADRID_TZ)) == "p2"
    assert tariff_period(datetime.datetime(2026, 12, 23, 19, 0, tzinfo=MADRID_TZ)) == "p1"
    assert tariff_period(datetime.datetime(2026, 12, 23, 22, 30, tzinfo=MADRID_TZ)) == "p2"

    # Saturday 2026-12-26 -> P3 all day
    assert tariff_period(datetime.datetime(2026, 12, 26, 12, 0, tzinfo=MADRID_TZ)) == "p3"
    assert tariff_period(datetime.datetime(2026, 12, 26, 20, 0, tzinfo=MADRID_TZ)) == "p3"

    # Friday 2026-12-25 (Christmas national holiday) -> P3 all day, next change Monday 08:00 (80h ahead!)
    assert tariff_period(datetime.datetime(2026, 12, 25, 11, 0, tzinfo=MADRID_TZ)) == "p3"
    assert tariff_period(datetime.datetime(2026, 12, 25, 19, 0, tzinfo=MADRID_TZ)) == "p3"
    from custom_components.enchufado.tariff import next_period_change

    assert next_period_change(datetime.datetime(2026, 12, 25, 0, 0, tzinfo=MADRID_TZ)) == ("p2", "08:00")


def test_dst_spring_forward_and_fall_back_windows():
    from custom_components.enchufado.tariff import compute_live_pvpc_summary

    # Spring-forward 2026-03-29 (23h day: 01:00+01 -> 03:00+02)
    spring = datetime.date(2026, 3, 29)
    base_s = madrid_timestamp(spring)
    prices_s = {base_s + i * 3600: (0.05 if i in (1, 2) else 0.20) for i in range(23)}
    s_sum = compute_live_pvpc_summary(prices_s, datetime.datetime(2026, 3, 29, 0, 10, tzinfo=MADRID_TZ))
    # Hour 1 (01:00+01) + Hour 2 (03:00+02) -> ends at 04:00 (never non-existent 02:00!)
    assert s_sum["best_2h_window"] == "01:00–04:00"

    # Fall-back 2026-10-25 (25h day: repeated 02:00+02 then 02:00+01)
    fall = datetime.date(2026, 10, 25)
    base_f = madrid_timestamp(fall)
    prices_f = {base_f + i * 3600: (0.04 if i in (2, 3) else 0.20) for i in range(25)}
    # At second 02:00 (fold=1, index 3), past 02:00+02 (index 2) must NOT be treated as upcoming!
    now_fold1 = datetime.datetime.fromtimestamp(base_f + 3 * 3600 + 600, MADRID_TZ)
    f_sum = compute_live_pvpc_summary(prices_f, now_fold1)
    assert f_sum["next_cheapest_hour"] == "02:00"
    assert f_sum["best_2h_window"] == "02:00–04:00"


def test_live_pvpc_summary_and_cheapest_windows():
    from custom_components.enchufado.tariff import compute_live_pvpc_summary

    day = datetime.date(2026, 12, 23)
    base = madrid_timestamp(day)
    # Build 24h prices with cheapest at 03:00 (0.05) and upcoming cheapest at 15:00 (0.08)
    prices = {}
    for h in range(24):
        if h == 3:
            p = 0.05
        elif h in (15, 16, 17):
            p = 0.08 if h == 15 else 0.09
        elif h in (10, 11, 12, 13, 18, 19, 20, 21):
            p = 0.22
        else:
            p = 0.14
        prices[base + h * 3600] = p

    now = datetime.datetime(2026, 12, 23, 11, 20, tzinfo=MADRID_TZ)
    summary = compute_live_pvpc_summary(prices, now)
    assert summary["current_price"] == 0.22
    assert summary["current_period"] == "p1"
    assert summary["today_min"] == 0.05
    assert summary["today_max"] == 0.22
    assert summary["cheapest_hour"] == "03:00"
    assert summary["next_cheapest_hour"] == "15:00"
    assert summary["next_cheapest_price"] == 0.08
    assert summary["best_2h_window"].startswith("15:00")
    assert summary["best_3h_window"].startswith("15:00")
    assert summary["next_change_hour"] == "14:00"
    assert summary["next_period"] == "p2"
    assert len(summary["today_prices"]) == 24
    assert summary["tomorrow_available"] is False


def test_monthly_analytics_projection_and_valley_share():
    from custom_components.enchufado.tariff import compute_monthly_analytics

    # December 2026 (31 days): 10 days of consumption (4 kWh/day P3, 2 kWh/day P2, 2 kWh/day P1)
    consumptions = {}
    prices = {}
    for d in range(1, 11):
        day = datetime.date(2026, 12, d)
        base = madrid_timestamp(day)
        # 02:00 (always P3), 08:00 (P2 on weekdays, P3 on weekends), 11:00 (P1 on weekdays, P3 on weekends)
        consumptions[base + 2 * 3600] = {"value": 4.0, "reading_type": "R"}
        consumptions[base + 8 * 3600] = {"value": 2.0, "reading_type": "R"}
        consumptions[base + 11 * 3600] = {"value": 2.0, "reading_type": "R"}
        prices[base + 2 * 3600] = 0.10
        prices[base + 8 * 3600] = 0.15
        prices[base + 11 * 3600] = 0.25

    bills = [
        {
            "start_date": datetime.date(2026, 11, 1),
            "end_date": datetime.date(2026, 11, 30),
            "total_cost": 100.0,
            "total_consumption": 300.0,
            "power_cost": 12.0,
            "energy_cost": 65.0,
            "rent_cost": 0.83,
            "tax_cost": 22.17,
        },
        {
            "start_date": datetime.date(2026, 12, 1),
            "end_date": datetime.date(2026, 12, 10),
            "total_cost": 31.0,
            "total_consumption": 80.0,
            "power_cost": 4.0,
            "energy_cost": 20.0,
            "rent_cost": 0.27,
            "tax_cost": 6.73,
        },
    ]

    stats = compute_monthly_analytics(consumptions, prices, bills, datetime.date(2026, 12, 12))
    assert stats["monthly_kwh"] == pytest.approx(80.0, abs=0.01)
    assert stats["current_bill"] == 31.0
    assert stats["previous_bill"] == 100.0
    # Projected to 31 days from 10 days billed: 31.0 * (31 / 10) = 96.10 €
    assert stats["projected_bill"] == pytest.approx(96.10, abs=0.1)
    assert stats["p1_pct"] + stats["p2_pct"] + stats["p3_pct"] == pytest.approx(100.0, abs=0.2)
    assert stats["p3_pct"] > 50.0  # weekends + 02:00 + Dec 6/8 holidays are all P3
    assert stats["last_data_date"] == datetime.date(2026, 12, 10)


async def test_coordinator_live_pvpc_fetches_esios_only_zero_datadis(monkeypatch, tmp_path):
    """Refreshing live PVPC prices must NEVER call Datadis and persists cache."""
    today = datetime.date.today()
    values = [
        {
            "datetime": datetime.datetime(
                today.year, today.month, today.day, h, 0, tzinfo=MADRID_TZ
            ).isoformat(),
            "value": 100.0 + h * 2.0,
        }
        for h in range(24)
    ]
    fake = install_fake_session(
        monkeypatch,
        [route("GET", r"api\.esios\.ree\.es", FakeResponse(200, json_data={"indicator": {"values": values}}))],
    )

    class _StubHass:
        class config:
            @staticmethod
            def path(*parts):
                return str(tmp_path.joinpath(*parts))

        async def async_add_executor_job(self, fn, *args):
            return fn(*args)

    coord = EnchufadoCoordinator(
        _StubHass(),
        None,
        {"esios_token": "tok", "cups": "ES0021", "distributor_code": "8", "point_type": 5},
        session=fake["session"],
    )
    notified = []
    unsub = coord.add_listener(lambda: notified.append(True))

    await coord.async_refresh_live_prices(force=True)
    # Zero Datadis calls!
    assert all("datadis" not in c["url"] for c in fake["calls"])
    assert len(coord.live_prices) == 24
    assert len(notified) == 1
    assert (tmp_path / "enchufado" / "pvpc_live_cache.json").exists()

    # Second call without force uses cache -> 0 new ESIOS calls
    calls_before = len(fake["calls"])
    await coord.async_refresh_live_prices(force=False)
    assert len(fake["calls"]) == calls_before
    unsub()
