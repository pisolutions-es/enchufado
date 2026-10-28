"""Session sharing across the three upstream clients.

The coordinator builds one HA session per config entry and hands it to the
Datadis, REE and CNMC clients; each client must reuse it instead of opening
its own, and must still put its per-request timeout on every call.
"""
import datetime

import pytest

from custom_components.enchufado import cnmc, ree
from custom_components.enchufado.const import BILLING_PERIODS_FILENAME  # noqa: F401
from custom_components.enchufado.ree import REE
from custom_components.enchufado.util import madrid_timestamp

from fakes import FakeResponse, FakeSession, route

pytestmark = pytest.mark.timeout(60)

DAY1 = datetime.date(2026, 3, 1)
DAY2 = datetime.date(2026, 3, 2)


class _SessionManagerStub:
    """Replaces async_create_clientsession(...) — counts instantiations."""

    def __init__(self, session):
        self._session = session
        self.created = 0
        self.timeouts = []

    def __call__(self, *args, **kwargs):
        self.created += 1
        if "timeout" in kwargs:
            self.timeouts.append(kwargs["timeout"])
        return self._session


def _install_session_manager(monkeypatch, module):
    """Point module.async_create_clientsession at a stub and return it."""
    manager = _SessionManagerStub(FakeSession([], []))
    monkeypatch.setattr(module, "async_create_clientsession", manager)
    return manager


def _ree_routes():
    """A minimal valid ESIOS payload routed by method+regex."""
    payload = {
        "indicator": {
            "values": [{"datetime": "2026-03-01T00:00:00+01:00", "value": 100.0}]
        }
    }
    return [route("GET", r"esios\.ree\.es.*", FakeResponse(200, json_data=payload))]


def _day_hours(day, value=0.5):
    return {
        madrid_timestamp(datetime.datetime(day.year, day.month, day.day, hour)): value
        for hour in range(24)
    }


async def test_ree_reuses_its_lazy_session(monkeypatch):
    manager = _install_session_manager(monkeypatch, ree)
    manager._session._routes = _ree_routes()
    client = REE(None, token="tok")

    await client.pvpc(DAY1, DAY1)
    await client.pvpc(DAY2, DAY2)

    assert manager.created == 1  # one session, two requests
    # The per-request timeout still rides on every call.
    calls = manager._session.calls
    assert len(calls) == 2
    for call in calls:
        assert call["kwargs"]["timeout"] is ree._TIMEOUT


async def test_ree_shared_session_survives_and_closes(monkeypatch):
    manager = _install_session_manager(monkeypatch, ree)
    manager._session._routes = _ree_routes()
    client = REE(None, token="tok")

    await client.pvpc(DAY1, DAY1)
    await client.close()
    await client.pvpc(DAY2, DAY2)

    assert manager.created == 2  # closed → a fresh session is built


async def test_ree_does_not_close_an_injected_session(monkeypatch):
    """The coordinator owns the entry's session; REE must not close it."""
    manager = _install_session_manager(monkeypatch, ree)
    session = FakeSession(_ree_routes(), [])
    client = REE(None, token="tok", session=session)

    await client.pvpc(DAY1, DAY1)
    await client.close()

    assert manager.created == 0
    assert session.closed is False


async def test_ree_parses_prices_over_shared_session(monkeypatch):
    manager = _install_session_manager(monkeypatch, ree)
    manager._session._routes = _ree_routes()
    client = REE(None, token="tok")

    prices = await client.pvpc(DAY1, DAY1)

    assert prices == {madrid_timestamp(DAY1): 0.1}  # MWh → €/kWh
    assert client.last_error is None


async def test_cnmc_reuses_the_passed_session():
    session = FakeSession([], [])
    period = {
        "start_date": DAY1,
        "end_date": DAY2,
        "power_high": 4.6,
        "power_low": 4.6,
    }
    consumptions = {**_day_hours(DAY1), **_day_hours(DAY2)}
    bill_payload = {
        "graficoGastoTotalActual": {
            "importeTotal": 50.0,
            "importePotencia": 10.0,
            "importeEnergia": 30.0,
            "importeAlquiler": 1.0,
            "importeIVA": 9.0,
        },
        "graficaConsumoDiario": {
            "consumosDiarios": [{"fecha": "01/03/2026"}, {"fecha": "02/03/2026"}]
        },
    }
    session._routes = [
        route(
            "POST",
            r"comparador\.cnmc\.gob\.es.*cargar.*",
            FakeResponse(200, text="file123-rest"),
        ),
        route(
            "GET",
            r"comparador\.cnmc\.gob\.es.*ofertas.*",
            FakeResponse(200, json_data=bill_payload),
        ),
    ]

    p1 = dict(period)
    await cnmc.calculate_bill(session, p1, "CUPS", consumptions, "28001")
    p2 = dict(period)
    await cnmc.calculate_bill(session, p2, "CUPS", consumptions, "28001")

    # 2 uploads + 2 bill requests on the passed session, each with its timeout.
    assert len(session.calls) == 4
    for call in session.calls:
        assert call["kwargs"]["timeout"] is cnmc._TIMEOUT
    assert p1["total_cost"] == 50.0
    assert p2["total_cost"] == 50.0
