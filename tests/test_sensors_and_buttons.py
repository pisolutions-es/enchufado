"""Real-HA tests for v1.4.0-fork native sensors and action buttons."""
from __future__ import annotations

import datetime

from homeassistant.helpers import entity_registry as er
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.enchufado.const import DOMAIN
from custom_components.enchufado.util import MADRID_TZ, madrid_timestamp

from fakes import FakeResponse, install_fake_session, route


def _mock_entry():
    return MockConfigEntry(
        domain=DOMAIN,
        title="ES0021000015390791GQ",
        data={
            "datadis_user": "12345678A",
            "datadis_password": "secret",
            "cups": "ES0021000015390791GQ",
            "distributor_code": "8",
            "point_type": 5,
            "power_high": 4.6,
            "power_low": 4.6,
            "zip_code": "47001",
            "esios_token": "tok-esios",
        },
        entry_id="entry_v140_test",
    )


async def test_sensors_and_buttons_created_and_populated(
    recorder_mock, hass, monkeypatch
):
    today = datetime.datetime.now(MADRID_TZ).date()
    values = [
        {
            "datetime": datetime.datetime(
                today.year, today.month, today.day, h, 0, tzinfo=MADRID_TZ
            ).isoformat(),
            "value": 90.0 + h * 5.0,
        }
        for h in range(24)
    ]
    fake = install_fake_session(
        monkeypatch,
        [
            route("POST", r"nikola-auth/tokens", FakeResponse(200, text="jwt-tok")),
            route("GET", r"get-consumption-data", FakeResponse(200, json_data=[])),
            route(
                "GET",
                r"api\.esios\.ree\.es",
                FakeResponse(200, json_data={"indicator": {"values": values}}),
            ),
        ],
    )
    entry = _mock_entry()
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    reg = er.async_get(hass)
    expected_sensors = [
        "pvpc_price",
        "tariff_period",
        "pvpc_cheapest_hour",
        "current_bill",
        "projected_bill",
        "monthly_consumption",
        "p3_valley_share",
        "last_data_date",
    ]
    for key in expected_sensors:
        eid = reg.async_get_entity_id("sensor", DOMAIN, f"{entry.entry_id}_{key}")
        assert eid is not None, f"Missing sensor for key={key}"

    expected_buttons = ["import_data", "refresh_pvpc", "reprocess_data"]
    for key in expected_buttons:
        eid = reg.async_get_entity_id("button", DOMAIN, f"{entry.entry_id}_{key}")
        assert eid is not None, f"Missing button for key={key}"

    # Verify live PVPC price & tariff period states populated from ESIOS!
    pvpc_eid = reg.async_get_entity_id("sensor", DOMAIN, f"{entry.entry_id}_pvpc_price")
    pvpc_state = hass.states.get(pvpc_eid)
    assert pvpc_state is not None
    assert float(pvpc_state.state) > 0
    assert pvpc_state.attributes.get("today_prices")

    period_eid = reg.async_get_entity_id("sensor", DOMAIN, f"{entry.entry_id}_tariff_period")
    period_state = hass.states.get(period_eid)
    assert period_state.state in ("p1", "p2", "p3")

    # Seed local consumption + bill snapshot and notify listeners
    coord = entry.runtime_data
    d = today - datetime.timedelta(days=3)
    base = madrid_timestamp(d)
    coord.latest_consumptions = {base + h * 3600: {"value": 0.5, "reading_type": "R"} for h in range(24)}
    coord.latest_prices = {base + h * 3600: 0.12 for h in range(24)}
    coord.latest_bills = [
        {
            "start_date": d.replace(day=1),
            "end_date": d,
            "total_cost": 45.5,
            "total_consumption": 150.0,
            "power_cost": 8.0,
            "energy_cost": 28.0,
            "rent_cost": 0.5,
            "tax_cost": 9.0,
        }
    ]
    coord.notify_listeners()
    await hass.async_block_till_done()

    bill_eid = reg.async_get_entity_id("sensor", DOMAIN, f"{entry.entry_id}_current_bill")
    assert float(hass.states.get(bill_eid).state) == 45.5
    proj_eid = reg.async_get_entity_id("sensor", DOMAIN, f"{entry.entry_id}_projected_bill")
    assert float(hass.states.get(proj_eid).state) >= 45.5
    kwh_eid = reg.async_get_entity_id("sensor", DOMAIN, f"{entry.entry_id}_monthly_consumption")
    assert float(hass.states.get(kwh_eid).state) == 12.0

    # Pressing refresh_pvpc button calls ESIOS ONLY (zero Datadis calls)
    datadis_calls_before = sum(1 for c in fake["calls"] if "datadis" in c["url"])
    btn_eid = reg.async_get_entity_id("button", DOMAIN, f"{entry.entry_id}_refresh_pvpc")
    await hass.services.async_call("button", "press", {"entity_id": btn_eid}, blocking=True)
    await hass.async_block_till_done()
    datadis_calls_after = sum(1 for c in fake["calls"] if "datadis" in c["url"])
    assert datadis_calls_after == datadis_calls_before

    assert await hass.config_entries.async_unload(entry.entry_id)
