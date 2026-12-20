"""Unit tests for the Datadis client: parsing, login flow, error paths."""
import datetime
import time

import pytest

from custom_components.enchufado import datadis
from custom_components.enchufado.datadis import Datadis, async_get_supplies
from custom_components.enchufado.util import MADRID_TZ, madrid_timestamp

from freezegun import freeze_time

from fakes import FakeResponse, install_fake_session, route


@pytest.fixture(autouse=True)
def no_datadis_sleep(monkeypatch):
    async def no_sleep(_seconds):
        return None

    monkeypatch.setattr(datadis, "_sleep", no_sleep)


def _make_datadis(session=None, user_files_path="", token="tok", hass=None) -> Datadis:
    client = Datadis(
        hass,
        user_files_path,
        "user",
        "pass",
        "ES-CUPS",
        "2",
        1,
        authorized_nif=None,
        session=session,
    )
    client._token = token
    return client


async def test_login_and_token_reuse(monkeypatch):
    fake = install_fake_session(monkeypatch, [
        route("POST", r"nikola-auth/tokens", FakeResponse(200, text="bearer-token")),
        route("GET", r"get-consumption-data", lambda **_: FakeResponse(200, json_data=[])),
    ])
    client = _make_datadis(session=fake["session"], token=None)
    d = datetime.date(2026, 3, 1)
    await client.consumptions(d, d)
    await client.consumptions(d + datetime.timedelta(days=1), d + datetime.timedelta(days=1))
    posts = [c for c in fake["calls"] if c["method"] == "POST"]
    assert len(posts) == 1  # one login, token reused


async def test_consumptions_parsing_and_reading_type(monkeypatch):
    curve = [
        {"date": "2026/03/01", "time": "01:00", "consumptionKWh": "0.5", "obtainMethod": "Real"},
        {"date": "2026/03/01", "time": "02:00", "consumptionKWh": "0.25", "obtainMethod": "Estimate"},
        {"date": "2026/03/01", "time": "garbage", "consumptionKWh": "1"},
    ]
    fake = install_fake_session(monkeypatch, [
        route("GET", r"get-consumption-data", FakeResponse(200, json_data={"timeCurve": curve})),
    ])
    client = _make_datadis(session=fake["session"])
    d = datetime.date(2026, 3, 1)
    result = await client.consumptions(d, d)
    t0 = madrid_timestamp(datetime.datetime(2026, 3, 1, 0))
    t1 = madrid_timestamp(datetime.datetime(2026, 3, 1, 1))
    assert result[t0] == {"value": 0.5, "reading_type": "R"}
    assert result[t1] == {"value": 0.25, "reading_type": "E"}
    assert len(result) == 2  # malformed record skipped, no exception


async def test_consumptions_out_of_range_filtered(monkeypatch):
    curve = [
        {"date": "2026/02/28", "time": "23:00", "consumptionKWh": "1", "obtainMethod": "Real"},
        {"date": "2026/03/01", "time": "01:00", "consumptionKWh": "1", "obtainMethod": "Real"},
    ]
    fake = install_fake_session(monkeypatch, [
        route("GET", r"get-consumption-data", FakeResponse(200, json_data=curve)),
    ])
    client = _make_datadis(session=fake["session"])
    d = datetime.date(2026, 3, 1)
    result = await client.consumptions(d, d)
    assert len(result) == 1


async def test_consumptions_401_refreshes_token_once(monkeypatch):
    state = {"logins": 0, "gets": 0}

    def post(**_):
        state["logins"] += 1
        return FakeResponse(200, text=f"tok{state['logins']}")

    def get(**_):
        state["gets"] += 1
        return FakeResponse(401 if state["gets"] == 1 else 200, json_data=[])

    fake = install_fake_session(monkeypatch, [
        route("POST", r"nikola-auth", post),
        route("GET", r"get-consumption-data", get),
    ])
    client = _make_datadis(session=fake["session"])
    d = datetime.date(2026, 3, 1)
    await client.consumptions(d, d)
    assert state["logins"] == 1
    assert state["gets"] == 2


async def test_consumptions_network_error_returns_empty(monkeypatch):
    def boom(**_):
        raise OSError("connection reset")

    fake = install_fake_session(monkeypatch, [route("GET", r"get-consumption-data", boom)])
    client = _make_datadis(session=fake["session"])
    d = datetime.date(2026, 3, 1)
    assert await client.consumptions(d, d) == {}


async def test_login_failure_returns_empty(monkeypatch):
    fake = install_fake_session(monkeypatch, [
        route("POST", r"nikola-auth", FakeResponse(401, text="bad creds")),
    ])
    client = _make_datadis(session=fake["session"], token=None)
    d = datetime.date(2026, 3, 1)
    assert await client.consumptions(d, d) == {}


async def test_get_supplies_normalizes(monkeypatch):
    payload = {"supplies": [
        {"cups": "A", "pointType": "1", "distributorCode": "2", "postalCode": "28001"},
        {"cups": "B", "pointType": 1, "distributorCode": 8},
        {"incomplete": True},
    ]}
    fake = install_fake_session(monkeypatch, [
        route("GET", r"get-supplies", FakeResponse(200, json_data=payload)),
    ])
    supplies = await async_get_supplies(fake["session"], "tok")
    assert len(supplies) == 2
    assert supplies[0]["distributor_name"] == "E-distribución"
    assert supplies[1]["distributor_name"] == "IDE"
    assert supplies[1]["point_type"] == 1


async def test_get_contract_detail_picks_latest(monkeypatch):
    payload = {"contract": [
        {"startDate": "2020-01-01", "contractedPowerkW": [3.0]},
        {"startDate": "2024-06-01", "contractedPowerkW": [4.6, 4.6]},
    ]}
    fake = install_fake_session(monkeypatch, [
        route("GET", r"get-contract-detail", FakeResponse(200, json_data=payload)),
    ])
    contract = await datadis.async_get_contract_detail(fake["session"], "tok", "CUPS", "2")
    assert contract["startDate"] == "2024-06-01"


# ------------------------------------------------------------- resilience

async def test_transient_error_is_retried(monkeypatch):
    state = {"attempts": 0}

    def flaky(**_):
        state["attempts"] += 1
        if state["attempts"] < 3:
            raise OSError("connection reset")
        return FakeResponse(200, json_data=[])

    fake = install_fake_session(monkeypatch, [route("GET", r"get-consumption-data", flaky)])
    client = _make_datadis(session=fake["session"])
    d = datetime.date(2026, 3, 1)
    assert await client.consumptions(d, d) == {}
    assert state["attempts"] == 3  # recovered on the third attempt


async def test_5xx_retried_then_gives_up(monkeypatch):
    fake = install_fake_session(monkeypatch, [
        route("GET", r"get-consumption-data", FakeResponse(503, text="unavailable")),
    ])
    client = _make_datadis(session=fake["session"])
    d = datetime.date(2026, 3, 1)
    assert await client.consumptions(d, d) == {}
    gets = [c for c in fake["calls"] if c["method"] == "GET"]
    assert len(gets) == datadis._MAX_RETRIES + 1  # bounded retries


async def test_retry_after_header_respected(monkeypatch):
    delays: list[float] = []

    async def capture_sleep(seconds):
        delays.append(seconds)

    monkeypatch.setattr(datadis, "_sleep", capture_sleep)
    state = {"gets": 0}

    def handler(**_):
        state["gets"] += 1
        if state["gets"] == 1:
            return FakeResponse(429, text="slow down", headers={"Retry-After": "7"})
        return FakeResponse(200, json_data=[])

    fake = install_fake_session(monkeypatch, [route("GET", r"get-consumption-data", handler)])
    client = _make_datadis(session=fake["session"])
    d = datetime.date(2026, 3, 1)
    await client.consumptions(d, d)
    assert delays == [7.0]  # waited exactly the advertised seconds


async def test_429_without_retry_after_sets_daily_quota(monkeypatch):
    fake = install_fake_session(monkeypatch, [
        route("GET", r"get-consumption-data", FakeResponse(429, text="quota")),
    ])
    client = _make_datadis(session=fake["session"])
    d = datetime.date(2026, 3, 1)
    await client.consumptions(d, d)
    gets_round1 = len([c for c in fake["calls"] if c["method"] == "GET"])
    assert client.quota_blocked_until() > time.time()
    # next cycle: short-circuited, no HTTP at all
    await client.consumptions(d, d)
    assert len([c for c in fake["calls"] if c["method"] == "GET"]) == gets_round1


async def test_shared_session_with_timeout(monkeypatch):
    fake = install_fake_session(monkeypatch, [
        route("GET", r"get-consumption-data", FakeResponse(200, json_data=[])),
    ])
    client = _make_datadis(session=None)
    d = datetime.date(2026, 3, 1)
    await client.consumptions(d, d)
    await client.consumptions(d + datetime.timedelta(days=1), d + datetime.timedelta(days=1))
    assert fake["manager"].created == 1  # one session for both requests
    assert fake["manager"].timeouts[0].total == datadis._TIMEOUT.total


async def test_close_session_recreates_next_time(monkeypatch):
    fake = install_fake_session(monkeypatch, [
        route("GET", r"get-consumption-data", FakeResponse(200, json_data=[])),
    ])
    client = _make_datadis(session=None)
    d = datetime.date(2026, 3, 1)
    await client.consumptions(d, d)
    await client.close()
    assert fake["closed"]  # underlying session was closed
    await client.consumptions(d, d)
    assert fake["manager"].created == 2  # fresh session after close


def test_quota_state_persists_atomically_and_reloads(tmp_path):
    """The quota window must survive a restart, and never be half-written."""
    client = _make_datadis(user_files_path=str(tmp_path))
    client._quota_blocked_until = 1_900_000_000.0

    client.persist_quota_state()

    state = tmp_path / "datadis_quota_state.json"
    assert state.exists()
    assert not (tmp_path / "datadis_quota_state.json.tmp").exists()  # no leftovers

    reloaded = _make_datadis(user_files_path=str(tmp_path))
    reloaded.load_quota_state()
    assert reloaded.quota_blocked_until() == 1_900_000_000.0


def test_quota_state_corrupt_file_is_ignored(tmp_path):
    """A truncated JSON must not raise nor poison the window."""
    (tmp_path / "datadis_quota_state.json").write_text("{not json")
    client = _make_datadis(user_files_path=str(tmp_path))

    client.load_quota_state()

    assert client.quota_blocked_until() == 0.0


@pytest.mark.parametrize(
    "payload",
    [
        "[]",
        "null",
        '"string"',
        '{"blocked_until": "abc"}',
        '{"blocked_until": null}',
        '{"blocked_until": []}',
    ],
)
def test_quota_state_malformed_payloads_are_ignored(tmp_path, payload):
    """Valid JSON that is not a {blocked_until: number} object must not crash setup."""
    (tmp_path / "datadis_quota_state.json").write_text(payload)
    client = _make_datadis(user_files_path=str(tmp_path))

    client.load_quota_state()

    assert client.quota_blocked_until() == 0.0


def test_next_midnight_follows_madrid_calendar_days():
    """+86400 s is 1 h off on the DST transition days."""
    import datetime as _dt

    with freeze_time(_dt.datetime(2026, 3, 29, 12, 0, tzinfo=MADRID_TZ)):
        spring = datadis._next_midnight()
    assert spring == _dt.datetime(2026, 3, 30, 0, 0, tzinfo=MADRID_TZ).timestamp()

    with freeze_time(_dt.datetime(2026, 10, 25, 12, 0, tzinfo=MADRID_TZ)):
        fall = datadis._next_midnight()
    assert fall == _dt.datetime(2026, 10, 26, 0, 0, tzinfo=MADRID_TZ).timestamp()


async def test_consumptions_401_after_refresh_reports_auth(monkeypatch):
    """A still-rejected fresh token is an auth failure, not a healthy cycle."""
    fake = install_fake_session(monkeypatch, [
        route("POST", r"nikola-auth", FakeResponse(200, text="fresh-token")),
        route("GET", r"get-consumption-data", FakeResponse(401, text="nope")),
    ])
    client = _make_datadis(session=fake["session"], token=None)
    d = datetime.date(2026, 3, 1)

    assert await client.consumptions(d, d) == {}
    assert client.last_error == "auth"


async def test_login_network_failure_reports_network_not_auth(monkeypatch):
    """A connectivity outage at login must not trigger the password reauth."""
    def boom(**_):
        raise OSError("dns fail")

    fake = install_fake_session(monkeypatch, [route("POST", r"nikola-auth", boom)])
    client = _make_datadis(session=fake["session"], token=None)
    d = datetime.date(2026, 3, 1)

    assert await client.consumptions(d, d) == {}
    assert client.last_error == "network"


async def test_login_rejected_reports_auth(monkeypatch):
    fake = install_fake_session(monkeypatch, [
        route("POST", r"nikola-auth", FakeResponse(401, text="bad creds")),
    ])
    client = _make_datadis(session=fake["session"], token=None)
    d = datetime.date(2026, 3, 1)

    assert await client.consumptions(d, d) == {}
    assert client.last_error == "auth"


async def test_consumptions_malformed_200_payload_reports_network(monkeypatch):
    fake = install_fake_session(monkeypatch, [
        route("GET", r"get-consumption-data",
              FakeResponse(200, json_data={"message": "server error"})),
    ])
    client = _make_datadis(session=fake["session"])
    d = datetime.date(2026, 3, 1)

    assert await client.consumptions(d, d) == {}
    assert client.last_error == "network"


async def test_consumptions_non_json_200_reports_network(monkeypatch):
    fake = install_fake_session(monkeypatch, [
        route("GET", r"get-consumption-data",
              FakeResponse(200, text="<html>blocked by WAF</html>")),
    ])
    client = _make_datadis(session=fake["session"])
    d = datetime.date(2026, 3, 1)

    assert await client.consumptions(d, d) == {}
    assert client.last_error == "network"


async def test_quota_window_reports_quota_not_auth(monkeypatch):
    """An active quota window must not surface as an auth failure.

    _ensure_token() returns False while the window is open, so consumptions()
    used to set last_error="auth" and Repairs asked the user to change a
    perfectly valid password.
    """
    fake = install_fake_session(monkeypatch, [])  # any HTTP call fails the test
    client = _make_datadis(session=fake["session"], token=None)
    client._quota_blocked_until = time.time() + 3600
    d = datetime.date(2026, 3, 1)

    assert await client.consumptions(d, d) == {}
    assert client.last_error == "quota"
    assert fake["calls"] == []


def _dst_records(times, day="2026/10/25", value="0.5"):
    return [
        {"date": day, "time": t, "consumptionKWh": value, "obtainMethod": "Real"}
        for t in times
    ]


async def test_dst_fall_back_25_hour_day_is_complete(monkeypatch):
    """25 October 2026 has 25 hours; the "25:00" record must not be dropped.

    strptime rejects hour 24, so that record used to fall into the except and
    the day stayed one hour short.
    """
    times = [f"{h:02d}:00" for h in range(1, 26)]
    fake = install_fake_session(monkeypatch, [
        route("GET", r"get-consumption-data",
              FakeResponse(200, json_data={"timeCurve": _dst_records(times)})),
    ])
    client = _make_datadis(session=fake["session"])
    d = datetime.date(2026, 10, 25)

    result = await client.consumptions(d, d)

    assert len(result) == 25
    base = madrid_timestamp(d)
    assert sorted(result) == [base + i * 3600 for i in range(25)]


async def test_dst_fall_back_duplicate_hour_is_not_collapsed(monkeypatch):
    """Distributors that repeat "03:00" must still yield 25 distinct hours."""
    times = [f"{h:02d}:00" for h in range(1, 25)]  # 01:00 … 24:00
    times.insert(3, "03:00")  # the repeated local hour
    fake = install_fake_session(monkeypatch, [
        route("GET", r"get-consumption-data",
              FakeResponse(200, json_data={"timeCurve": _dst_records(times)})),
    ])
    client = _make_datadis(session=fake["session"])
    d = datetime.date(2026, 10, 25)

    result = await client.consumptions(d, d)

    assert len(result) == 25
    base = madrid_timestamp(d)
    assert sorted(result) == [base + i * 3600 for i in range(25)]


async def test_regular_day_is_unchanged(monkeypatch):
    """The DST logic must not shift an ordinary 24-hour day."""
    times = [f"{h:02d}:00" for h in range(1, 25)]
    fake = install_fake_session(monkeypatch, [
        route("GET", r"get-consumption-data",
              FakeResponse(200, json_data={"timeCurve": _dst_records(times, day="2026/03/01")})),
    ])
    client = _make_datadis(session=fake["session"])
    d = datetime.date(2026, 3, 1)

    result = await client.consumptions(d, d)

    assert len(result) == 24
    base = madrid_timestamp(d)
    assert sorted(result) == [base + i * 3600 for i in range(24)]


async def test_dst_spring_forward_23_hour_day(monkeypatch):
    """29 March 2026 has 23 hours; parsing must yield 23 contiguous hours."""
    times = [f"{h:02d}:00" for h in range(1, 24)]
    fake = install_fake_session(monkeypatch, [
        route("GET", r"get-consumption-data",
              FakeResponse(200, json_data={"timeCurve": _dst_records(times, day="2026/03/29")})),
    ])
    client = _make_datadis(session=fake["session"])
    d = datetime.date(2026, 3, 29)

    result = await client.consumptions(d, d)

    assert len(result) == 23
    base = madrid_timestamp(d)
    assert sorted(result) == [base + i * 3600 for i in range(23)]
