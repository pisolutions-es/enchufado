"""Entry lifecycle: setup/unload and config entry compatibility."""
import asyncio

import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.enchufado.const import (
    CONF_CUPS,
    CONF_DISTRIBUTOR_CODE,
    CONF_ESIOS_TOKEN,
    CONF_POINT_TYPE,
    DOMAIN,
)

from fakes import FakeResponse, install_fake_session, patch_clientsession, route

pytestmark = pytest.mark.timeout(60)


def _entry_data():
    return {
        "datadis_user": "u",
        "datadis_password": "p",
        CONF_CUPS: "CUPS-A",
        CONF_DISTRIBUTOR_CODE: "2",
        CONF_POINT_TYPE: 1,
        "power_high": 4.6,
        "power_low": 4.6,
        "zip_code": "28001",
        CONF_ESIOS_TOKEN: "",
    }


async def _mock_apis(monkeypatch):
    fake = install_fake_session(monkeypatch, [
        route("POST", r"nikola-auth", FakeResponse(200, text="tok")),
        route("GET", r"get-consumption-data", FakeResponse(200, json_data=[])),
        route("GET", r"api\.esios\.ree\.es",
              FakeResponse(200, json_data={"indicator": {"values": []}})),
    ])
    patch_clientsession(monkeypatch, fake["session"])


async def test_setup_and_unload_roundtrip(recorder_mock, hass, monkeypatch):
    """A config entry with the historical schema loads, sets up and unloads."""
    await _mock_apis(monkeypatch)
    entry = MockConfigEntry(domain=DOMAIN, data=_entry_data(), version=1)
    entry.add_to_hass(hass)

    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    from homeassistant.config_entries import ConfigEntryState

    assert hass.config_entries.async_entries(DOMAIN)[0].state is ConfigEntryState.LOADED
    assert hass.services.has_service(DOMAIN, "import_energy_data")
    assert hass.services.has_service(DOMAIN, "force_import_energy_data")
    assert hass.services.has_service(DOMAIN, "reprocess_energy_data")

    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    assert not hass.services.has_service(DOMAIN, "import_energy_data")


async def test_migrate_refuses_newer_version(recorder_mock, hass):
    entry = MockConfigEntry(domain=DOMAIN, data=_entry_data(), version=2)
    entry.add_to_hass(hass)
    assert not await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()


async def test_number_entity_added(recorder_mock, hass, monkeypatch):
    await _mock_apis(monkeypatch)
    entry = MockConfigEntry(domain=DOMAIN, data=_entry_data(), version=1)
    entry.add_to_hass(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    entity_id = "number.enchufado_bills_number"
    # has_entity_name + device name → "Enchufado Facturas a mostrar" style id;
    # accept either form since the id itself must stay stable across upgrades.
    found = hass.states.get(entity_id) or hass.states.get("number.enchufado_facturas_a_mostrar")
    assert found is not None
    assert float(found.state) == 5.0


async def test_overlapping_import_triggers_are_coalesced(recorder_mock, hass, monkeypatch):
    """Two triggers while an import is running must not stack duplicate imports."""
    await _mock_apis(monkeypatch)
    entry = MockConfigEntry(domain=DOMAIN, data=_entry_data(), version=1)
    entry.add_to_hass(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    from custom_components.enchufado import coordinator

    started = asyncio.Event()
    release = asyncio.Event()
    calls = []

    async def slow_import(_self, force=False):
        calls.append(force)
        started.set()
        await release.wait()

    monkeypatch.setattr(coordinator.EnchufadoCoordinator, "import_energy_data", slow_import)

    async def _pump_until(condition, iterations=100):
        for _ in range(iterations):
            await asyncio.sleep(0)
            if condition():
                return True
        return False

    hass.async_create_task(
        hass.services.async_call(DOMAIN, "import_energy_data", blocking=False)
    )
    assert await _pump_until(started.is_set), "first import never started"

    # second trigger while the first import is still in flight
    hass.async_create_task(
        hass.services.async_call(DOMAIN, "import_energy_data", blocking=False)
    )
    assert await _pump_until(lambda: len(calls) > 0 or calls == [False])
    assert calls == [False]  # the overlapping trigger was coalesced away

    release.set()
    await hass.async_block_till_done()  # first import finishes, flag resets
    # a later trigger runs again
    await hass.services.async_call(DOMAIN, "force_import_energy_data", blocking=True)
    await hass.async_block_till_done()
    assert calls == [False, True]


async def test_options_override_entry_data(recorder_mock, hass, monkeypatch):
    """Credentials saved by the options flow must win over entry.data.

    The options flow writes into entry.options; setup used to read entry.data
    only, so a re-entered password never reached the Datadis client.
    """
    await _mock_apis(monkeypatch)
    entry = MockConfigEntry(
        domain=DOMAIN,
        data=_entry_data(),
        options={"datadis_password": "new-pass", CONF_ESIOS_TOKEN: "tok-esios"},
        version=1,
    )
    entry.add_to_hass(hass)

    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    coordinator = entry.runtime_data
    assert coordinator.datadis_password == "new-pass"
    assert coordinator.datadis.password == "new-pass"
    assert coordinator.esios_token == "tok-esios"
    assert coordinator.ree.last_error is None


async def test_scheduled_import_sleep_cancelled_on_unload(recorder_mock, hass, monkeypatch):
    """Unloading never lets a pending jittered import import after teardown."""
    await _mock_apis(monkeypatch)
    entry = MockConfigEntry(domain=DOMAIN, data=_entry_data(), version=1)
    entry.add_to_hass(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    from custom_components.enchufado import coordinator

    calls = []

    async def counting_import(_self, force=False):
        calls.append(force)

    monkeypatch.setattr(coordinator.EnchufadoCoordinator, "import_energy_data", counting_import)

    # asyncio.sleep ignores HA's async_fire_time_changed, so the 0-3600 s
    # jitter must be pinned to a SHORT real delay (a few seconds) instead of
    # the default hour; globally patching asyncio.sleep instead would park
    # HA's own timer helpers and hang block_till_done. The low-but-real delay
    # keeps the jitter pending when the unload starts, which is the scenario
    # under test.
    monkeypatch.setattr("custom_components.enchufado.randint", lambda a, b: 3)

    import datetime as _dt
    from homeassistant.util import dt as dt_util
    from pytest_homeassistant_custom_component.common import async_fire_time_changed

    # Fire the next 06:30 in the hass local timezone: async_track_time_change
    # schedules in hass.config.time_zone, so a UTC timestamp silently missed
    # the tracker whenever the real UTC clock was past 06:30 local.
    local_now = dt_util.now(dt_util.get_time_zone(hass.config.time_zone))
    trigger = (local_now + _dt.timedelta(days=1)).replace(
        hour=6, minute=30, second=0, microsecond=0
    )
    async_fire_time_changed(hass, trigger)
    # Let the eager-started scheduled-import task reach its jitter sleep
    # WITHOUT block_till_done — that would await the sleep and let the import
    # run while the entry is still loaded, which is correct behaviour but not
    # what is being tested here.
    for _ in range(100):
        await asyncio.sleep(0)
        if entry._tasks:
            break
    assert entry._tasks, "scheduled import never reached its jitter sleep"

    # Unload while the jitter is still pending. HA's unload awaits the entry's
    # tracked tasks (bounded) after the component has already shut down the
    # coordinator, so when the sleep elapses inside that window _import_task
    # sees the coordinator shut down and is a no-op — the import never runs.
    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)

    # The jitter would now have elapsed; a leaked timer would import after
    # unload. Fire another time change to prove the tracker was removed too.
    async_fire_time_changed(hass, dt_util.utcnow() + _dt.timedelta(hours=2))
    await hass.async_block_till_done(wait_background_tasks=True)
    assert calls == []  # no import fired from the sleep that spanned the unload


async def test_force_import_while_running_is_queued(recorder_mock, hass, monkeypatch):
    """A forced import requested mid-run must run afterwards, not be dropped."""
    await _mock_apis(monkeypatch)
    entry = MockConfigEntry(domain=DOMAIN, data=_entry_data(), version=1)
    entry.add_to_hass(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    from custom_components.enchufado import coordinator

    started = asyncio.Event()
    release = asyncio.Event()
    calls = []

    async def slow_import(_self, force=False):
        calls.append(force)
        started.set()
        await release.wait()

    monkeypatch.setattr(coordinator.EnchufadoCoordinator, "import_energy_data", slow_import)

    async def _pump_until(condition, iterations=100):
        for _ in range(iterations):
            await asyncio.sleep(0)
            if condition():
                return True
        return False

    hass.async_create_task(
        hass.services.async_call(DOMAIN, "import_energy_data", blocking=False)
    )
    assert await _pump_until(started.is_set)

    hass.async_create_task(
        hass.services.async_call(DOMAIN, "force_import_energy_data", blocking=False)
    )
    assert await _pump_until(
        lambda: entry.runtime_data.pending_force is True
    )
    assert calls == [False]

    release.set()
    await hass.async_block_till_done()

    assert calls == [False, True], "the queued forced import never ran"


async def test_reprocess_is_ignored_while_import_runs(recorder_mock, hass, monkeypatch, caplog):
    """reprocess must not read the CSV while an import is rewriting it."""
    await _mock_apis(monkeypatch)
    entry = MockConfigEntry(domain=DOMAIN, data=_entry_data(), version=1)
    entry.add_to_hass(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    from custom_components.enchufado import coordinator

    reprocessed = []

    async def fake_reprocess(_self):
        reprocessed.append(True)

    monkeypatch.setattr(
        coordinator.EnchufadoCoordinator, "reprocess_energy_data", fake_reprocess
    )

    entry.runtime_data.import_running = True
    await hass.services.async_call(DOMAIN, "reprocess_energy_data", blocking=True)
    await hass.async_block_till_done()

    assert reprocessed == []
    assert any("reprocess_energy_data ignored" in r.message for r in caplog.records)


async def test_background_import_and_reprocess_failures_are_logged(
    recorder_mock, hass, monkeypatch, caplog
):
    """A raising background task must be logged and still release the guard."""
    import logging

    await _mock_apis(monkeypatch)
    entry = MockConfigEntry(domain=DOMAIN, data=_entry_data(), version=1)
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    from custom_components.enchufado import coordinator

    async def import_boom(_self, force=False):
        raise RuntimeError("import exploded")

    async def reprocess_boom(_self):
        raise RuntimeError("reprocess exploded")

    monkeypatch.setattr(coordinator.EnchufadoCoordinator, "import_energy_data", import_boom)
    monkeypatch.setattr(
        coordinator.EnchufadoCoordinator, "reprocess_energy_data", reprocess_boom
    )
    coordinator_obj = entry.runtime_data

    with caplog.at_level(logging.ERROR, logger="custom_components.enchufado"):
        await hass.services.async_call(DOMAIN, "import_energy_data", blocking=True)
        await hass.async_block_till_done()
        assert coordinator_obj.import_running is False
        await hass.services.async_call(DOMAIN, "reprocess_energy_data", blocking=True)
        await hass.async_block_till_done()
        assert coordinator_obj.import_running is False

    messages = [r.getMessage() for r in caplog.records]
    assert any("import exploded" in m for m in messages)
    assert any("reprocess exploded" in m for m in messages)


async def test_unload_removes_the_summary_state(recorder_mock, hass, monkeypatch):
    """enchufado.current_bill is injected without an entity: unload must remove it."""
    await _mock_apis(monkeypatch)
    entry = MockConfigEntry(domain=DOMAIN, data=_entry_data(), version=1)
    entry.add_to_hass(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    from custom_components.enchufado.const import CURRENT_BILL_STATE

    hass.states.async_set(CURRENT_BILL_STATE, "12.34 €", {"friendly_name": "Factura actual"})
    assert hass.states.get(CURRENT_BILL_STATE) is not None

    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()

    assert hass.states.get(CURRENT_BILL_STATE) is None


async def test_config_flow_sets_unique_id_and_refuses_duplicates(recorder_mock, hass, monkeypatch):
    """The CUPS is the unique id: a second entry for the same supply aborts."""
    fake = install_fake_session(monkeypatch, [
        route("POST", r"nikola-auth", FakeResponse(200, text="tok")),
        route("GET", r"get-supplies", FakeResponse(200, json_data=[{
            "cups": "CUPS-A",
            "pointType": 1,
            "distributorCode": "2",
            "postalCode": "28001",
            "address": "Calle Falsa 1",
        }])),
        route("GET", r"get-contract-detail", FakeResponse(200, json_data={
            "contractedPowerkW": [4.6, 4.6],
        })),
        route("GET", r"get-consumption-data", FakeResponse(200, json_data=[])),
        route("GET", r"api\.esios\.ree\.es",
              FakeResponse(200, json_data={"indicator": {"values": []}})),
    ])
    patch_clientsession(monkeypatch, fake["session"])

    async def _run_flow():
        result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": "user"})
        if result["type"] == "abort":
            # single_config_entry makes HA refuse a second flow up front.
            return result
        assert result["type"] == "form"
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            {"datadis_user": "u", "datadis_password": "p", "esios_token": "tok"},
        )
        assert result["step_id"] == "cups"
        return await hass.config_entries.flow.async_configure(
            result["flow_id"], {CONF_CUPS: "CUPS-A (E-distribución)"}
        )

    result = await _run_flow()
    assert result["type"] == "create_entry"
    await hass.async_block_till_done()

    entries = hass.config_entries.async_entries(DOMAIN)
    assert entries[0].unique_id == "CUPS-A"

    duplicate = await _run_flow()
    # manifest.json declares single_config_entry, so HA aborts the second
    # flow up front; the unique_id check covers the case where that flag is
    # ever dropped (or a CUPS is re-added after deleting the entry).
    assert duplicate["type"] == "abort"
    assert duplicate["reason"] in ("already_configured", "single_instance_allowed")
    assert len(hass.config_entries.async_entries(DOMAIN)) == 1


async def test_options_flow_persists_and_reloads_the_entry(recorder_mock, hass, monkeypatch):
    """End-to-end C1 regression: the real options flow must reach the coordinator.

    Runs through hass.config_entries.options.async_init, so HA writes the
    result into entry.options and the update listener reloads the entry — the
    path that used to leave the old password in place.
    """
    await _mock_apis(monkeypatch)
    entry = MockConfigEntry(domain=DOMAIN, data=_entry_data(), version=1)
    entry.add_to_hass(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert result["type"] == "form"
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {"datadis_password": "brand-new-pass", CONF_ESIOS_TOKEN: "tok-esios"},
    )
    assert result["type"] == "create_entry"
    await hass.async_block_till_done()

    coordinator = entry.runtime_data
    assert entry.options["datadis_password"] == "brand-new-pass"
    assert coordinator.datadis_password == "brand-new-pass"
    assert coordinator.datadis.password == "brand-new-pass"
    assert coordinator.esios_token == "tok-esios"


async def test_a_rejected_password_starts_the_reauth_flow_once(
    recorder_mock, hass, monkeypatch
):
    """A 401 must open the reauth flow, not just a passive repair issue."""
    await _mock_apis(monkeypatch)
    entry = MockConfigEntry(domain=DOMAIN, data=_entry_data(), version=1)
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    coordinator = entry.runtime_data
    # What datadis.consumptions() leaves behind after a 401 on the token.
    coordinator.datadis.last_error = "auth"
    coordinator._start_reauth_if_credentials_rejected()
    await hass.async_block_till_done()

    flows = [
        f for f in hass.config_entries.flow.async_progress()
        if f["context"].get("source") == "reauth"
        and f["context"].get("entry_id") == entry.entry_id
    ]
    assert len(flows) == 1
    assert flows[0]["handler"] == DOMAIN

    # The next import cycle must not stack a second flow on top.
    coordinator._start_reauth_if_credentials_rejected()
    await hass.async_block_till_done()
    assert len([
        f for f in hass.config_entries.flow.async_progress()
        if f["context"].get("source") == "reauth"
    ]) == 1


async def test_a_healthy_import_does_not_start_reauth(
    recorder_mock, hass, monkeypatch
):
    await _mock_apis(monkeypatch)
    entry = MockConfigEntry(domain=DOMAIN, data=_entry_data(), version=1)
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    coordinator = entry.runtime_data
    assert coordinator.datadis.last_error is None
    coordinator._start_reauth_if_credentials_rejected()
    await hass.async_block_till_done()
    assert not [
        f for f in hass.config_entries.flow.async_progress()
        if f["context"].get("source") == "reauth"
    ]
