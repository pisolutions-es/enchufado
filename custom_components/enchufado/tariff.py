"""Spanish 2.0TD tariff period logic, live PVPC analytics, and monthly projections."""
from __future__ import annotations

import calendar
import datetime
from typing import Any

from .util import MADRID_TZ, madrid_timestamp

TARIFF_PERIODS = ("p1", "p2", "p3")

# Fixed-date national holidays in Spain treated as P3 (Valle) all day under
# CNMC Circular 3/2020 (non-substitutable national holidays + Epiphany Jan 6).
_FIXED_NATIONAL_HOLIDAYS = frozenset({
    (1, 1),    # Año Nuevo
    (1, 6),    # Epifanía del Señor
    (5, 1),    # Fiesta del Trabajo
    (8, 15),   # Asunción de la Virgen
    (10, 12),  # Fiesta Nacional de España
    (11, 1),   # Todos los Santos
    (12, 6),   # Día de la Constitución
    (12, 8),   # Inmaculada Concepción
    (12, 25),  # Natividad del Señor
})


def is_valley_day(day: datetime.date) -> bool:
    """Return True on weekends and Spanish fixed national holidays (all-day P3)."""
    return day.weekday() >= 5 or (day.month, day.day) in _FIXED_NATIONAL_HOLIDAYS


def tariff_period(dt_value: datetime.datetime) -> str:
    """Return Spanish 2.0TD period ('p1', 'p2', or 'p3') for a datetime."""
    local = dt_value.astimezone(MADRID_TZ) if dt_value.tzinfo else dt_value.replace(tzinfo=MADRID_TZ)
    if is_valley_day(local.date()):
        return "p3"
    hour = local.hour
    if hour < 8:
        return "p3"
    if (10 <= hour < 14) or (18 <= hour < 22):
        return "p1"
    return "p2"


def next_period_change(now_local: datetime.datetime) -> tuple[str, str]:
    """Return (next_period, 'HH:00') for the next 2.0TD period boundary."""
    cur = tariff_period(now_local)
    probe = now_local.replace(minute=0, second=0, microsecond=0)
    base_ts = int(probe.timestamp())
    for step in range(1, 168):
        cand = datetime.datetime.fromtimestamp(base_ts + step * 3600, MADRID_TZ)
        p = tariff_period(cand)
        if p != cur:
            return p, cand.strftime("%H:00")
    return cur, probe.strftime("%H:00")


def _best_contiguous_window(
    items: list[tuple[int, datetime.datetime, float]], width: int
) -> str | None:
    """Return 'HH:00–HH:00' for the lowest-average contiguous *width*-hour block."""
    if len(items) < width:
        return None
    best_avg = None
    best_start_ts = None
    best_start_dt = None
    for i in range(len(items) - width + 1):
        window = items[i : i + width]
        consecutive = all(
            (window[j + 1][0] - window[j][0]) == 3600
            for j in range(width - 1)
        )
        if not consecutive:
            continue
        avg = sum(p for _, _, p in window) / width
        if best_avg is None or avg < best_avg:
            best_avg = avg
            best_start_ts = window[0][0]
            best_start_dt = window[0][1]
    if best_start_ts is None or best_start_dt is None:
        return None
    end_dt = datetime.datetime.fromtimestamp(best_start_ts + width * 3600, MADRID_TZ)
    return f"{best_start_dt.strftime('%H:00')}–{end_dt.strftime('%H:00')}"


def compute_live_pvpc_summary(
    live_prices: dict[int, float],
    now: datetime.datetime | None = None,
) -> dict[str, Any]:
    """Build real-time PVPC summary and chart-ready today/tomorrow arrays."""
    now_local = (
        now.astimezone(MADRID_TZ)
        if now is not None and now.tzinfo is not None
        else (now.replace(tzinfo=MADRID_TZ) if now is not None else datetime.datetime.now(MADRID_TZ))
    )
    today = now_local.date()
    tomorrow = today + datetime.timedelta(days=1)
    cur_hour_dt = now_local.replace(minute=0, second=0, microsecond=0)
    cur_ts = int(cur_hour_dt.timestamp())

    cur_period = tariff_period(now_local)
    next_p, next_change_h = next_period_change(now_local)

    today_items: list[tuple[int, datetime.datetime, float]] = []
    tomorrow_items: list[tuple[int, datetime.datetime, float]] = []
    for ts, price in sorted(live_prices.items()):
        dt_loc = datetime.datetime.fromtimestamp(ts, MADRID_TZ)
        if dt_loc.date() == today:
            today_items.append((ts, dt_loc, float(price)))
        elif dt_loc.date() == tomorrow:
            tomorrow_items.append((ts, dt_loc, float(price)))

    current_price = live_prices.get(cur_ts)
    if current_price is not None:
        current_price = round(float(current_price), 5)

    today_prices = [
        {"time": d.isoformat(), "price": round(p, 5), "period": tariff_period(d)}
        for _, d, p in today_items
    ]
    tomorrow_prices = [
        {"time": d.isoformat(), "price": round(p, 5), "period": tariff_period(d)}
        for _, d, p in tomorrow_items
    ]

    today_min = today_max = today_mean = None
    cheapest_hour = None
    cheapest_price = None
    if today_items:
        _, min_dt, min_val = min(today_items, key=lambda x: x[2])
        _, _, max_val = max(today_items, key=lambda x: x[2])
        today_min = round(min_val, 5)
        today_max = round(max_val, 5)
        today_mean = round(sum(p for _, _, p in today_items) / len(today_items), 5)
        cheapest_hour = min_dt.strftime("%H:00")
        cheapest_price = today_min

    # Upcoming hours using real Unix timestamps (immune to PEP 495 DST fold bugs)
    upcoming = [
        (ts, d, p)
        for ts, d, p in (today_items + tomorrow_items)
        if ts >= cur_ts
    ]
    next_cheapest_hour = None
    next_cheapest_price = None
    if upcoming:
        _, nc_dt, nc_val = min(upcoming, key=lambda x: x[2])
        next_cheapest_hour = nc_dt.strftime("%H:00")
        next_cheapest_price = round(nc_val, 5)

    return {
        "current_price": current_price,
        "current_period": cur_period,
        "next_period": next_p,
        "next_change_hour": next_change_h,
        "is_cheapest_window": (
            current_price is not None
            and today_mean is not None
            and current_price <= today_mean
        ),
        "today_min": today_min,
        "today_max": today_max,
        "today_mean": today_mean,
        "cheapest_hour": cheapest_hour,
        "cheapest_price": cheapest_price,
        "next_cheapest_hour": next_cheapest_hour,
        "next_cheapest_price": next_cheapest_price,
        "best_2h_window": _best_contiguous_window(upcoming, 2),
        "best_3h_window": _best_contiguous_window(upcoming, 3),
        "tomorrow_available": len(tomorrow_items) >= 23,
        "tomorrow_mean": (
            round(sum(p for _, _, p in tomorrow_items) / len(tomorrow_items), 5)
            if tomorrow_items
            else None
        ),
        "today_prices": today_prices,
        "tomorrow_prices": tomorrow_prices,
    }


def compute_monthly_analytics(
    consumptions: dict[int, dict[str, Any]],
    prices: dict[int, float],
    billing_periods: list[dict[str, Any]],
    today: datetime.date | None = None,
) -> dict[str, Any]:
    """Compute current-month consumption, P1/P2/P3 breakdown, and bill projection."""
    ref_today = today or datetime.datetime.now(MADRID_TZ).date()
    last_data_date = None
    if consumptions:
        last_data_date = datetime.datetime.fromtimestamp(
            max(consumptions.keys()), MADRID_TZ
        ).date()

    # Use the latest month present in data (current calendar month if data exists,
    # else fall back to the month of last_data_date so the dashboard stays populated
    # on days 1–2 of a new month before Datadis publishes day 1).
    target_year, target_month = ref_today.year, ref_today.month
    if last_data_date is not None:
        has_this_month = any(
            datetime.datetime.fromtimestamp(ts, MADRID_TZ).date().year == target_year
            and datetime.datetime.fromtimestamp(ts, MADRID_TZ).date().month == target_month
            for ts in consumptions
        )
        if not has_this_month:
            target_year, target_month = last_data_date.year, last_data_date.month

    prev_year, prev_month = (
        (target_year - 1, 12) if target_month == 1 else (target_year, target_month - 1)
    )

    p_kwh = {"p1": 0.0, "p2": 0.0, "p3": 0.0}
    monthly_energy_cost = 0.0
    prev_month_kwh = 0.0
    days_with_data: set[datetime.date] = set()

    for ts, entry in consumptions.items():
        kwh = float(entry.get("value", 0.0)) if isinstance(entry, dict) else float(entry)
        dt_loc = datetime.datetime.fromtimestamp(ts, MADRID_TZ)
        d = dt_loc.date()
        if d.year == target_year and d.month == target_month:
            p = tariff_period(dt_loc)
            p_kwh[p] += kwh
            days_with_data.add(d)
            if ts in prices:
                monthly_energy_cost += kwh * float(prices[ts])
        elif d.year == prev_year and d.month == prev_month:
            prev_month_kwh += kwh

    monthly_kwh = sum(p_kwh.values())
    if monthly_kwh > 0:
        p1_pct = round(100.0 * p_kwh["p1"] / monthly_kwh, 1)
        p2_pct = round(100.0 * p_kwh["p2"] / monthly_kwh, 1)
        p3_pct = round(100.0 * p_kwh["p3"] / monthly_kwh, 1)
        avg_price_kwh = round(monthly_energy_cost / monthly_kwh, 4) if monthly_energy_cost > 0 else None
    else:
        p1_pct = p2_pct = p3_pct = None
        avg_price_kwh = None

    # Latest calculated CNMC bills
    priced_bills = [
        b
        for b in (billing_periods or [])
        if isinstance(b.get("total_cost"), (int, float))
    ]
    latest_bill = priced_bills[-1] if priced_bills else None
    prev_bill = priced_bills[-2] if len(priced_bills) >= 2 else None

    current_bill = round(float(latest_bill["total_cost"]), 2) if latest_bill else None
    previous_bill = round(float(prev_bill["total_cost"]), 2) if prev_bill else None
    mom_delta_pct = None
    if current_bill is not None and previous_bill and previous_bill > 0:
        mom_delta_pct = round(100.0 * (current_bill - previous_bill) / previous_bill, 1)

    days_in_month = calendar.monthrange(target_year, target_month)[1]
    projected_bill = None
    days_elapsed = len(days_with_data)
    daily_avg_cost = None
    daily_avg_kwh = round(monthly_kwh / days_elapsed, 2) if days_elapsed > 0 else None

    if latest_bill is not None:
        b_start = latest_bill.get("start_date")
        b_end = latest_bill.get("end_date")
        if (
            isinstance(b_start, datetime.date)
            and isinstance(b_end, datetime.date)
            and b_start.year == target_year
            and b_start.month == target_month
        ):
            billed_days = max(1, (b_end - b_start).days + 1)
            b_month_days = calendar.monthrange(b_start.year, b_start.month)[1]
            daily_avg_cost = round(float(latest_bill["total_cost"]) / billed_days, 2)
            projected_bill = round(float(latest_bill["total_cost"]) * (b_month_days / billed_days), 2)
            days_elapsed = billed_days
            days_in_month = b_month_days

    lag_days = (ref_today - last_data_date).days if last_data_date else None

    return {
        "month": f"{target_year:04d}-{target_month:02d}",
        "monthly_kwh": round(monthly_kwh, 2) if monthly_kwh > 0 else (0.0 if consumptions else None),
        "monthly_energy_cost": round(monthly_energy_cost, 2) if monthly_kwh > 0 else None,
        "previous_month_kwh": round(prev_month_kwh, 2) if prev_month_kwh > 0 else None,
        "p1_kwh": round(p_kwh["p1"], 2),
        "p2_kwh": round(p_kwh["p2"], 2),
        "p3_kwh": round(p_kwh["p3"], 2),
        "p1_pct": p1_pct,
        "p2_pct": p2_pct,
        "p3_pct": p3_pct,
        "avg_price_kwh": avg_price_kwh,
        "current_bill": current_bill,
        "previous_bill": previous_bill,
        "mom_delta_pct": mom_delta_pct,
        "latest_bill": latest_bill,
        "projected_bill": projected_bill,
        "days_elapsed": days_elapsed,
        "days_in_month": days_in_month,
        "daily_avg_cost": daily_avg_cost,
        "daily_avg_kwh": daily_avg_kwh,
        "last_data_date": last_data_date,
        "lag_days": lag_days,
    }
