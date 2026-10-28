"""Sensitive identifiers must never reach the logs in clear text.

HA logs are routinely pasted into public issues, so the CUPS (supply point),
the postal code, the authorized NIF and the API tokens must be masked or
dropped before anything is logged.
"""
import logging
import types

from custom_components.enchufado import datadis
from custom_components.enchufado.coordinator import EnchufadoCoordinator
from custom_components.enchufado.util import mask_cups

from fakes import FakeSession

CUPS = "ES0021000012345678AB"
ZIP = "28001"
NIF = "12345678Z"
USER = "user@example.com"
PASSWORD = "s3cr3t-pass"
TOKEN = "esios-token-value"


class FakeHass:
    def __init__(self, path):
        self.config = types.SimpleNamespace(path=lambda *_a: path)


def _config():
    return {
        "datadis_user": USER,
        "datadis_password": PASSWORD,
        "authorized_nif": NIF,
        "esios_token": TOKEN,
        "cups": CUPS,
        "zip_code": ZIP,
        "power_high": 4.6,
        "power_low": 4.6,
        "distributor_code": "0021",
        "point_type": 1,
    }


def test_set_config_debug_log_redacts_personal_data(caplog):
    """The set_config dump must not contain the CUPS, NIF, zip, user or tokens."""
    caplog.set_level(logging.DEBUG, logger="custom_components.enchufado.coordinator")

    EnchufadoCoordinator(
        FakeHass("/tmp/enchufado-privacy"),
        None,
        _config(),
        session=FakeSession([], []),
    )

    text = "\n".join(r.getMessage() for r in caplog.records)
    assert text, "expected a debug dump"
    for secret in (CUPS, ZIP, NIF, USER, PASSWORD, TOKEN):
        assert secret not in text, f"{secret} leaked into the logs"


def test_mask_cups_keeps_prefix_and_tail():
    assert mask_cups(CUPS) == "ES0021***78AB"
    assert mask_cups("short") == "***"
    assert mask_cups("") == "<none>"
    assert CUPS not in mask_cups(CUPS)


def test_redact_strips_query_string_from_exception_text():
    """aiohttp embeds the full URL (cups + authorizedNif) in ClientError text."""
    raw = (
        "Cannot connect to host datadis.es:443 ssl:default "
        f"[ClientConnectorError] GET https://datadis.es/api-private/api/"
        f"get-consumption-data?cups={CUPS}&authorizedNif={NIF}"
    )
    safe = datadis._redact(raw)

    assert CUPS not in safe
    assert NIF not in safe
    assert "<redacted>" in safe
    assert "get-consumption-data" in safe  # endpoint still identifiable


def test_redact_is_a_noop_without_query():
    assert datadis._redact("timeout") == "timeout"
