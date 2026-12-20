"""Per-entry state isolation (M1 refactor).

Before the refactor the coordinator, the Datadis quota window, the PVPC cache
and the aiohttp sessions were module/class level singletons, so a second
config entry silently overwrote the first one's credentials, health signals
and data files. These tests pin the per-entry contract.
"""
import pytest
from homeassistant.config_entries import ConfigEntryState
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.enchufado import coordinator as coord_mod
from custom_components.enchufado import datadis as datadis_mod
from custom_components.enchufado import ree as ree_mod
from custom_components.enchufado import _prepare_data_dir
from custom_components.enchufado.const import (
    BILLING_PERIODS_FILENAME,
    DOMAIN,
    ENERGY_FILENAME,
)
from custom_components.enchufado.coordinator import (
    EnchufadoCoordinator,
    data_dir_for_entry,
)

from fakes import FakeResponse, FakeSession, route

pytestmark = pytest.mark.timeout(60)


def _config(cups="CUPS-A", token=""):
    return {
        "datadis_user": "u",
        "datadis_password": "p",
        "cups": cups,
        "distributor_code": "2",
        "point_type": 1,
        "power_high": 4.6,
        "power_low": 4.6,
        "zip_code": "28001",
        "esios_token": token,
    }


def _routes():
    return [
        route("POST", r"nikola-auth", FakeResponse(200, text="tok")),
        route("GET", r"get-consumption-data", FakeResponse(200, json_data=[])),
        route(
            "GET",
            r"api\.esios\.ree\.es",
            FakeResponse(200, json_data={"indicator": {"values": []}}),
        ),
    ]


def test_data_dir_is_namespaced_per_entry(hass):
    entry = MockConfigEntry(domain=DOMAIN, data=_config(), entry_id="abcdef")
    base = hass.config.path(DOMAIN)
    assert data_dir_for_entry(hass, entry) == f"{base}/abcdef"
    # Test-only coordinators (entry=None) keep the legacy flat layout.
    assert data_dir_for_entry(hass, None) == base


async def test_two_coordinators_share_no_state(hass):
    entry_a = MockConfigEntry(domain=DOMAIN, data=_config("CUPS-A"), entry_id="aaa")
    entry_b = MockConfigEntry(domain=DOMAIN, data=_config("CUPS-B"), entry_id="bbb")
    coord_a = EnchufadoCoordinator(
        hass, entry_a, _config("CUPS-A"), session=FakeSession([], [])
    )
    coord_b = EnchufadoCoordinator(
        hass, entry_b, _config("CUPS-B"), session=FakeSession([], [])
    )

    assert coord_a.datadis is not coord_b.datadis
    assert coord_a.ree is not coord_b.ree
    assert coord_a.user_files_path != coord_b.user_files_path
    assert coord_a.energy_file != coord_b.energy_file
    assert coord_a.billing_periods_file != coord_b.billing_periods_file

    # Health signals, quota window and the import guards are per instance.
    coord_a.datadis.last_error = "auth"
    coord_a.datadis.set_quota_blocked_until(1_900_000_000.0)
    coord_a.ree.last_error = "network"
    coord_a.import_running = True
    coord_a.pending_force = True

    assert coord_b.datadis.last_error is None
    assert coord_b.datadis.quota_blocked_until() == 0.0
    # Same class-level default, but this entry has no ESIOS token of its own.
    assert coord_b.ree.last_error == "no_token"
    assert coord_b.import_running is False
    assert coord_b.pending_force is False


def test_legacy_data_files_are_adopted_by_the_entry(hass, tmp_path):
    """Upgrading must not lose the locally stored ~2-year history."""
    base = tmp_path
    data_path = tmp_path / "entry1"
    (base / ENERGY_FILENAME).write_text("date,timestamp,consumption,price,reading_type\n")
    (base / BILLING_PERIODS_FILENAME).write_text("start_date,end_date\n")
    (base / "datadis_quota_state.json").write_text('{"blocked_until": 0}')

    datadis = datadis_mod.Datadis(
        hass, str(data_path), "u", "p", "CUPS", "2", 1, session=FakeSession([], [])
    )
    _prepare_data_dir(str(base), str(data_path), datadis)

    assert not (base / ENERGY_FILENAME).exists()
    assert (data_path / ENERGY_FILENAME).exists()
    assert (data_path / BILLING_PERIODS_FILENAME).exists()
    assert (data_path / "datadis_quota_state.json").exists()

    # A second run is a no-op (files already in place, nothing left behind).
    _prepare_data_dir(str(base), str(data_path), datadis)
    assert (data_path / ENERGY_FILENAME).exists()


def test_legacy_adoption_failure_is_non_fatal(hass, tmp_path, monkeypatch, caplog):
    """A permission error moving legacy files must not abort entry setup."""
    base = tmp_path
    data_path = tmp_path / "entry1"
    (base / ENERGY_FILENAME).write_text("date,timestamp,consumption,price,reading_type\n")
    datadis = datadis_mod.Datadis(
        hass, str(data_path), "u", "p", "CUPS", "2", 1, session=FakeSession([], [])
    )

    def boom(_src, _dst):
        raise OSError("permission denied")

    monkeypatch.setattr("custom_components.enchufado.os.replace", boom)

    _prepare_data_dir(str(base), str(data_path), datadis)

    assert (base / ENERGY_FILENAME).exists()
    assert any("could not adopt" in r.getMessage() for r in caplog.records)


async def test_two_entries_get_their_own_session_and_services_survive(
    recorder_mock, hass, monkeypatch
):
    sessions = []

    def factory(*args, **kwargs):
        session = FakeSession(_routes(), [])
        sessions.append(session)
        return session

    monkeypatch.setattr(coord_mod, "async_create_clientsession", factory)
    monkeypatch.setattr(datadis_mod, "async_create_clientsession", factory)
    monkeypatch.setattr(ree_mod, "async_create_clientsession", factory)

    entry_a = MockConfigEntry(domain=DOMAIN, data=_config("CUPS-A"), version=1)
    entry_b = MockConfigEntry(domain=DOMAIN, data=_config("CUPS-B"), version=1)
    entry_a.add_to_hass(hass)
    entry_b.add_to_hass(hass)

    # Adding an entry to a running hass schedules its setup; only set up the
    # ones that have not been loaded yet.
    for entry in (entry_a, entry_b):
        if entry.state is not ConfigEntryState.LOADED:
            assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
    assert entry_a.state is ConfigEntryState.LOADED
    assert entry_b.state is ConfigEntryState.LOADED

    assert entry_a.runtime_data is not entry_b.runtime_data
    coord_a = entry_a.runtime_data
    coord_b = entry_b.runtime_data
    assert coord_a.session is not coord_b.session
    assert len(sessions) == 2
    assert hass.services.has_service(DOMAIN, "import_energy_data")

    # Unloading one entry must not tear down the other one's services.
    assert await hass.config_entries.async_unload(entry_a.entry_id)
    await hass.async_block_till_done()
    assert hass.services.has_service(DOMAIN, "import_energy_data")
    # HA deletes entry.runtime_data on unload, so hold the coordinator first.
    assert coord_a.session.closed is True
    assert coord_b.session.closed is False

    assert await hass.config_entries.async_unload(entry_b.entry_id)
    await hass.async_block_till_done()
    assert not hass.services.has_service(DOMAIN, "import_energy_data")
