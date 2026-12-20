"""Sensitive identifiers must never reach the logs in clear text.

HA logs are routinely pasted into public issues, so the CUPS (supply point),
the postal code, the authorized NIF and the API tokens must be masked or
dropped before anything is logged.
"""
import logging
import types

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


def test_coordinator_init_debug_log_redacts_personal_data(caplog):
    """The coordinator init dump must not contain the CUPS, NIF, zip, user or tokens."""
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
    from custom_components.enchufado.util import redact_url

    safe = redact_url(raw)

    assert CUPS not in safe
    assert NIF not in safe
    assert "<redacted>" in safe
    assert "get-consumption-data" in safe  # endpoint still identifiable


async def test_cnmc_error_log_redacts_the_zip_code(monkeypatch, caplog):
    """CNMC URLs carry codigoPostal: exception text must be redacted like Datadis."""
    import datetime as dt
    import logging

    from custom_components.enchufado import cnmc
    from custom_components.enchufado.util import madrid_timestamp
    from fakes import FakeResponse, install_fake_session, route

    period = {
        "start_date": dt.date(2026, 1, 1),
        "end_date": dt.date(2026, 1, 2),
        "power_high": 4.6,
        "power_low": 4.6,
    }
    start = madrid_timestamp(dt.date(2026, 1, 1))
    consumptions = {start + i * 3600: 0.5 for i in range(48)}

    def fail_bill(**_):
        raise OSError(
            "Cannot connect: GET https://comparador.cnmc.gob.es/api/publico/ofertas/pvpc"
            f"?tipoContador=I&codigoPostal={ZIP}&x=1"
        )

    fake = install_fake_session(monkeypatch, [
        route("POST", r"cargar/curvaConsumo", FakeResponse(200, text="AB9-x")),
        route("GET", r"ofertas/pvpc", fail_bill),
    ])
    caplog.set_level(logging.ERROR, logger="custom_components.enchufado.cnmc")
    await cnmc.calculate_bill(fake["session"], period, "CUPS", consumptions, ZIP)

    text = "\n".join(r.getMessage() for r in caplog.records)
    assert ZIP not in text
    assert "<redacted>" in text


def test_redact_is_a_noop_without_query():
    from custom_components.enchufado.util import redact_url

    assert redact_url("timeout") == "timeout"
