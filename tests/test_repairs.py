"""Repair-issue lifecycle (audit T5): issues appear and clear with client health."""
import pytest
from homeassistant.helpers import issue_registry as ir
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.enchufado import repairs
from custom_components.enchufado.const import DOMAIN
from custom_components.enchufado.coordinator import EnchufadoCoordinator

from fakes import FakeSession

pytestmark = pytest.mark.timeout(60)


def _issue_ids(hass):
    return {issue_id for (domain, issue_id) in ir.async_get(hass).issues if domain == DOMAIN}


def _make_coord(hass):
    entry = MockConfigEntry(domain=DOMAIN, data={}, entry_id="entry1")
    config = {
        "datadis_user": "u",
        "datadis_password": "p",
        "cups": "CUPS",
        "distributor_code": "2",
        "point_type": 1,
        "esios_token": "tok",
    }
    coord = EnchufadoCoordinator(hass, entry, config, session=FakeSession([], []))
    return entry, coord


async def test_datadis_error_creates_issue_and_recovery_clears(hass):
    entry, coord = _make_coord(hass)
    coord.datadis.last_error = "network"
    coord.ree.last_error = None
    await repairs.async_manage_repairs(hass, coord, entry)
    assert f"enchufado_datadis_unavailable_{entry.entry_id}" in _issue_ids(hass)

    coord.datadis.last_error = "quota"
    await repairs.async_manage_repairs(hass, coord, entry)  # updated in place, no duplicate
    assert len(_issue_ids(hass)) == 1

    coord.datadis.last_error = None
    await repairs.async_manage_repairs(hass, coord, entry)
    assert _issue_ids(hass) == set()


async def test_ree_auth_error_maps_to_token_issue(hass):
    entry, coord = _make_coord(hass)
    coord.datadis.last_error = None
    coord.ree.last_error = "auth"
    await repairs.async_manage_repairs(hass, coord, entry)
    issues = ir.async_get(hass)
    issue_key = f"enchufado_esios_unavailable_{entry.entry_id}"
    issue = issues.async_get_issue(DOMAIN, issue_key)
    assert issue is not None
    assert issue.severity is ir.IssueSeverity.ERROR
    assert issue.translation_key == "esios_token_rejected"

    coord.ree.last_error = None
    await repairs.async_manage_repairs(hass, coord, entry)
    assert issues.async_get_issue(DOMAIN, issue_key) is None


async def test_clear_repairs_on_unload_removes_stale_issues(hass):
    entry, coord = _make_coord(hass)
    coord.ree.last_error = "network"
    await repairs.async_manage_repairs(hass, coord, entry)
    assert _issue_ids(hass) == {f"enchufado_esios_unavailable_{entry.entry_id}"}
    await repairs.async_clear_repairs(hass, entry)
    assert _issue_ids(hass) == set()
    await repairs.async_clear_repairs(hass, entry)  # idempotent


async def test_manage_repairs_never_raises(hass, monkeypatch):
    """A broken issue registry must not take down the import cycle."""
    entry, coord = _make_coord(hass)
    monkeypatch.setattr(repairs, "_manage", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom")))
    await repairs.async_manage_repairs(hass, coord, entry)  # swallowed
