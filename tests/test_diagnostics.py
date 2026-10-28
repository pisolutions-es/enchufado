"""Diagnostics must be safe to paste into a public issue."""
import json

from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.enchufado.const import (
    BILLING_PERIODS_FILENAME,
    CONF_CUPS,
    CONF_ESIOS_TOKEN,
    DOMAIN,
    ENERGY_FILENAME,
)
from custom_components.enchufado.coordinator import EnchufadoCoordinator
from custom_components.enchufado.diagnostics import async_get_config_entry_diagnostics

from fakes import FakeSession

CUPS = "ES0021000012345678AB"
NIF = "12345678Z"
USER = "user@example.com"
PASSWORD = "s3cr3t-pass"
TOKEN = "esios-token-value"
ZIP = "28001"


def _entry_data():
    return {
        "datadis_user": USER,
        "datadis_password": PASSWORD,
        "authorized_nif": NIF,
        CONF_CUPS: CUPS,
        "distributor_code": "2",
        "point_type": 1,
        "power_high": 4.6,
        "power_low": 4.6,
        "zip_code": ZIP,
        CONF_ESIOS_TOKEN: TOKEN,
    }


async def test_diagnostics_redacts_personal_data(hass, tmp_path):
    entry = MockConfigEntry(
        domain=DOMAIN,
        data=_entry_data(),
        options={CONF_ESIOS_TOKEN: TOKEN},
        version=1,
        unique_id=CUPS,
    )
    entry.add_to_hass(hass)

    coordinator = EnchufadoCoordinator(
        hass, entry, {**entry.data, **entry.options}, session=FakeSession([], [])
    )
    coordinator.user_files_path = str(tmp_path)
    coordinator.datadis._quota_blocked_until = 1_900_000_000.0
    coordinator.ree.last_error = "no_token"
    entry.runtime_data = coordinator
    (tmp_path / ENERGY_FILENAME).write_text("date,timestamp,consumption,price,reading_type\n")

    diag = await async_get_config_entry_diagnostics(hass, entry)
    text = json.dumps(diag)

    for secret in (CUPS, NIF, USER, PASSWORD, TOKEN, ZIP):
        assert secret not in text, f"{secret} leaked into diagnostics"

    assert diag["entry"]["data"]["datadis_password"] == "**REDACTED**"
    assert diag["entry"]["options"][CONF_ESIOS_TOKEN] == "**REDACTED**"
    assert diag["entry"]["unique_id"] == "**REDACTED**"

    # Useful support data survives the redaction.
    assert diag["health"]["ree_last_error"] == "no_token"
    assert diag["health"]["quota_blocked_until"] is not None
    assert diag["files"][ENERGY_FILENAME]["exists"] is True
    assert diag["files"][BILLING_PERIODS_FILENAME]["exists"] is False


async def test_diagnostics_without_files(hass, tmp_path):
    entry = MockConfigEntry(domain=DOMAIN, data=_entry_data(), version=1)
    entry.add_to_hass(hass)

    coordinator = EnchufadoCoordinator(
        hass, entry, dict(entry.data), session=FakeSession([], [])
    )
    coordinator.user_files_path = str(tmp_path)
    coordinator.datadis._quota_blocked_until = 0.0
    coordinator.ree.last_error = None
    entry.runtime_data = coordinator

    diag = await async_get_config_entry_diagnostics(hass, entry)

    assert diag["health"]["quota_blocked_until"] is None
    assert diag["files"][ENERGY_FILENAME] == {"exists": False}
