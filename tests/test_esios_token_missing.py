"""MAJOR-3 regression test: esios_token_missing repair issue is reachable.

Before the fix nothing ever set REE.last_error = "no_token", so the
esios_token_missing repair issue (strings, severity, mapping all shipped)
was dead code and the CHANGELOG claim about "missing" ESIOS token errors
surfacing as repair issues was false.
"""
import types

import pytest
from homeassistant.helpers import issue_registry as ir

from custom_components.enchufado import repairs
from custom_components.enchufado.const import DOMAIN
from custom_components.enchufado.coordinator import EnchufadoCoordinator

from fakes import FakeSession

pytestmark = pytest.mark.timeout(60)


def _config(token):
    return {
        "datadis_user": "u",
        "datadis_password": "p",
        "cups": "CUPS",
        "distributor_code": "2",
        "point_type": 1,
        "esios_token": token,
    }


class _FakeConfig:
    """hass stand-in: `hass.config.path(...)` is the only attribute used."""

    config = None

    def __init__(self):
        self.config = self

    def path(self, *_args):
        return "/tmp/enchufado-test"


async def test_missing_token_sets_no_token_signal():
    entry = types.SimpleNamespace(entry_id="entry1")
    coord = EnchufadoCoordinator(_FakeConfig(), entry, _config(""), session=FakeSession([], []))
    assert coord.ree.last_error == "no_token"

    from custom_components.enchufado.repairs import _REE_KEYS

    assert _REE_KEYS["no_token"] == "esios_token_missing"


async def test_present_token_clears_no_token_signal():
    entry = types.SimpleNamespace(entry_id="entry1")
    coord = EnchufadoCoordinator(_FakeConfig(), entry, _config("tok"), session=FakeSession([], []))
    assert coord.ree.last_error is None


async def test_missing_token_surfaces_esios_token_missing_issue(hass):
    """End to end: coordinator init wires the signal, the repairs pass raises the
    issue with the shipped translation key."""
    entry = types.SimpleNamespace(entry_id="entry1")
    coord = EnchufadoCoordinator(hass, entry, _config(""), session=FakeSession([], []))
    await repairs.async_manage_repairs(hass, coord, entry)

    issues = ir.async_get(hass)
    issue_key = f"enchufado_esios_unavailable_{entry.entry_id}"
    issue = issues.async_get_issue(DOMAIN, issue_key)
    assert issue is not None
    assert issue.translation_key == "esios_token_missing"
    assert issue.severity is ir.IssueSeverity.ERROR

    # Adding a token (reload → new coordinator) clears it on the next cycle.
    coord2 = EnchufadoCoordinator(hass, entry, _config("tok"), session=FakeSession([], []))
    await repairs.async_manage_repairs(hass, coord2, entry)
    assert issues.async_get_issue(DOMAIN, issue_key) is None
