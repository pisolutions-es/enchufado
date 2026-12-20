"""Config flow tests with mocked Datadis HTTP."""
import pytest

from custom_components.enchufado.const import (
    CONF_CUPS,
    CONF_DISTRIBUTOR_CODE,
    CONF_ESIOS_TOKEN,
    CONF_POINT_TYPE,
    CONF_POWER_HIGH,
    CONF_POWER_LOW,
    CONF_ZIP_CODE,
    DOMAIN,
)

from custom_components.enchufado import config_flow

from fakes import FakeResponse, install_fake_session, patch_clientsession, route

SUPPLIES = {"supplies": [
    {"cups": "CUPS-A", "pointType": "1", "distributorCode": "2", "postalCode": "28001"},
    {"cups": "CUPS-B", "pointType": "1", "distributorCode": "3"},
]}
CONTRACT = {"contract": [{"startDate": "2024-01-01", "contractedPowerkW": [5.75, 3.3]}]}


@pytest.fixture
def mock_datadis(monkeypatch):
    """Login+supplies always OK; entry setup's background import gets empty data."""
    def _setup(routes):
        fake = install_fake_session(monkeypatch, [
            *routes,
            route("POST", r"nikola-auth", FakeResponse(200, text="tok")),
            route("GET", r"get-supplies", FakeResponse(200, json_data=SUPPLIES)),
            route("GET", r"get-consumption-data", FakeResponse(200, json_data=[])),
            route("GET", r"api\.esios\.ree\.es",
                  FakeResponse(200, json_data={"indicator": {"values": []}})),
        ])
        patch_clientsession(monkeypatch, fake["session"])
        return fake
    return _setup


async def test_full_flow_creates_entry(recorder_mock, hass, mock_datadis):
    mock_datadis([route("GET", r"get-contract-detail", FakeResponse(200, json_data=CONTRACT))])
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": "user"},
        data={"datadis_user": "user", "datadis_password": "pw",
              "authorized_nif": "", CONF_ESIOS_TOKEN: "reetok"},
    )
    assert result["type"] == "form"
    assert result["step_id"] == "cups"

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], user_input={CONF_CUPS: "CUPS-A (E-distribución)"},
    )
    assert result["type"] == "create_entry"
    assert result["title"] == "CUPS-A"
    entry = hass.config_entries.async_entries(DOMAIN)[0]
    assert entry.data[CONF_CUPS] == "CUPS-A"
    assert entry.data[CONF_DISTRIBUTOR_CODE] == "2"
    assert entry.data[CONF_POINT_TYPE] == 1
    assert entry.data[CONF_POWER_HIGH] == 5.75
    assert entry.data[CONF_POWER_LOW] == 3.3
    assert entry.data[CONF_ZIP_CODE] == "28001"


async def test_login_failure_shows_cannot_connect(recorder_mock, hass, monkeypatch):
    fake = install_fake_session(monkeypatch, [
        route("POST", r"nikola-auth", FakeResponse(401, text="no")),
    ])
    patch_clientsession(monkeypatch, fake["session"])
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": "user"},
        data={"datadis_user": "u", "datadis_password": "p",
              "authorized_nif": "", CONF_ESIOS_TOKEN: "t"},
    )
    assert result["type"] == "form"
    assert result["errors"] == {"base": "cannot_connect"}


async def test_no_supplies_shows_error(recorder_mock, hass, monkeypatch):
    fake = install_fake_session(monkeypatch, [
        route("POST", r"nikola-auth", FakeResponse(200, text="tok")),
        route("GET", r"get-supplies", FakeResponse(200, json_data={"supplies": []})),
    ])
    patch_clientsession(monkeypatch, fake["session"])
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": "user"},
        data={"datadis_user": "u", "datadis_password": "p",
              "authorized_nif": "", CONF_ESIOS_TOKEN: "t"},
    )
    assert result["type"] == "form"
    assert result["errors"] == {"base": "no_supplies"}


async def test_contract_fetch_failure_falls_back_to_defaults(recorder_mock, hass, mock_datadis):
    def boom(**_):
        raise OSError("contract endpoint down")

    mock_datadis([route("GET", r"get-contract-detail", boom)])
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": "user"},
        data={"datadis_user": "u", "datadis_password": "p",
              "authorized_nif": "", CONF_ESIOS_TOKEN: "t"},
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], user_input={CONF_CUPS: "CUPS-B (E-redes)"},
    )
    assert result["type"] == "create_entry"
    entry = hass.config_entries.async_entries(DOMAIN)[0]
    assert entry.data[CONF_POWER_HIGH] == 4.6
    assert entry.data[CONF_POWER_LOW] == 4.6
    assert entry.data[CONF_ZIP_CODE] == ""


async def test_two_flows_do_not_share_supplies_state(recorder_mock, hass, mock_datadis):
    """Class-attribute leakage guard: two concurrent flows must stay isolated."""
    mock_datadis([route("GET", r"get-contract-detail", FakeResponse(200, json_data=CONTRACT))])
    flow1 = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": "user"},
        data={"datadis_user": "u", "datadis_password": "p",
              "authorized_nif": "", CONF_ESIOS_TOKEN: "t"},
    )
    # Abandon flow1 at the cups step; start flow2 fresh.
    flow2 = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": "user"},
        data={"datadis_user": "u", "datadis_password": "p",
              "authorized_nif": "", CONF_ESIOS_TOKEN: "t"},
    )
    assert flow2["step_id"] == "cups"
    # Both flows may still be in progress; configuring either must work.
    result = await hass.config_entries.flow.async_configure(
        flow2["flow_id"], user_input={CONF_CUPS: "CUPS-B (E-redes)"},
    )
    assert result["type"] == "create_entry"


def _entry_data(password="old"):
    return {
        "datadis_user": "u",
        "datadis_password": password,
        "authorized_nif": None,
        CONF_CUPS: "CUPS-A",
        CONF_DISTRIBUTOR_CODE: "2",
        CONF_POINT_TYPE: 1,
        CONF_POWER_HIGH: 4.6,
        CONF_POWER_LOW: 4.6,
        CONF_ZIP_CODE: "28001",
        CONF_ESIOS_TOKEN: "",
    }


async def _loaded_entry(hass, mock_datadis, password="old"):
    from pytest_homeassistant_custom_component.common import MockConfigEntry

    mock_datadis([])
    entry = MockConfigEntry(domain=DOMAIN, data=_entry_data(password), version=1)
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry


async def test_reauth_replaces_the_stored_password(recorder_mock, hass, mock_datadis):
    """A 401 is only fixable by the user: the flow updates the credentials."""
    from homeassistant.config_entries import ConfigEntryState

    entry = await _loaded_entry(hass, mock_datadis)

    result = await hass.config_entries.flow.async_init(
        DOMAIN,
        context={"source": "reauth", "entry_id": entry.entry_id},
        data=entry.data,
    )
    assert result["type"] == "form"
    assert result["step_id"] == "reauth_confirm"

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        user_input={"datadis_user": "u", "datadis_password": "new"},
    )
    await hass.async_block_till_done()

    assert result["type"] == "abort"
    assert result["reason"] == "reauth_successful"
    assert entry.data["datadis_password"] == "new"
    # Everything else in the entry must survive the reauth.
    assert entry.data[CONF_CUPS] == "CUPS-A"
    assert entry.data[CONF_ESIOS_TOKEN] == ""
    assert entry.state is ConfigEntryState.LOADED


async def test_reauth_rejects_a_password_datadis_still_refuses(
    recorder_mock, hass, monkeypatch
):
    """A wrong password must not overwrite the stored one."""
    calls = {"login": 0}

    def login(**_):
        calls["login"] += 1
        if calls["login"] == 1:  # entry setup
            return FakeResponse(200, text="tok")
        return FakeResponse(401, text="no")

    fake = install_fake_session(monkeypatch, [
        route("POST", r"nikola-auth", login),
        route("GET", r"get-consumption-data", FakeResponse(200, json_data=[])),
        route("GET", r"api\.esios\.ree\.es",
              FakeResponse(200, json_data={"indicator": {"values": []}})),
    ])
    patch_clientsession(monkeypatch, fake["session"])

    from pytest_homeassistant_custom_component.common import MockConfigEntry

    entry = MockConfigEntry(domain=DOMAIN, data=_entry_data(), version=1)
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    result = await hass.config_entries.flow.async_init(
        DOMAIN,
        context={"source": "reauth", "entry_id": entry.entry_id},
        data=entry.data,
    )
    assert result["step_id"] == "reauth_confirm"

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        user_input={"datadis_user": "u", "datadis_password": "wrong"},
    )
    assert result["type"] == "form"
    assert result["errors"] == {"base": "cannot_connect"}
    assert entry.data["datadis_password"] == "old"


async def test_reauth_overrides_options_credentials_and_reloads_once(
    recorder_mock, hass, mock_datadis, monkeypatch
):
    """Reauth must beat entry.options (which win over entry.data at setup)
    and must not reload the entry twice."""
    from pytest_homeassistant_custom_component.common import MockConfigEntry

    mock_datadis([])
    entry = MockConfigEntry(
        domain=DOMAIN,
        data=_entry_data("old-pass"),
        options={"datadis_user": "opt-user", "datadis_password": "opt-pass"},
        version=1,
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.runtime_data.datadis_password == "opt-pass"

    reloads = []
    original = type(hass.config_entries).async_reload

    async def counting_reload(self, entry_id):
        reloads.append(entry_id)
        return await original(self, entry_id)

    monkeypatch.setattr(type(hass.config_entries), "async_reload", counting_reload)

    result = await hass.config_entries.flow.async_init(
        DOMAIN,
        context={"source": "reauth", "entry_id": entry.entry_id},
        data=entry.data,
    )
    assert result["type"] == "form"
    assert result["step_id"] == "reauth_confirm"
    # The form must prefill the effective username (options win over data).
    defaults = {
        str(key): key.default()
        for key in result["data_schema"].schema
        if callable(getattr(key, "default", None))
    }
    assert defaults.get("datadis_user") == "opt-user"

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        user_input={"datadis_user": "new-user", "datadis_password": "new-pass"},
    )
    await hass.async_block_till_done()

    assert result["type"] == "abort"
    assert result["reason"] == "reauth_successful"
    assert entry.data["datadis_user"] == "new-user"
    assert entry.data["datadis_password"] == "new-pass"
    # Stale credentials must not shadow the new ones in the data+options merge.
    assert "datadis_user" not in entry.options
    assert "datadis_password" not in entry.options
    assert entry.runtime_data.datadis_user == "new-user"
    assert entry.runtime_data.datadis_password == "new-pass"
    assert reloads.count(entry.entry_id) == 1


def _options_entry_data():
    return {
        "datadis_user": "old-user",
        "datadis_password": "old-pass",
        "authorized_nif": None,
        CONF_ESIOS_TOKEN: "old-token",
        CONF_CUPS: "ES0012345678901234567890",
        CONF_DISTRIBUTOR_CODE: "2",
        CONF_POINT_TYPE: 1,
        CONF_POWER_HIGH: 4.6,
        CONF_POWER_LOW: 4.6,
        CONF_ZIP_CODE: "28001",
    }


async def _options_entry(hass, mock_datadis):
    from pytest_homeassistant_custom_component.common import MockConfigEntry

    mock_datadis([])
    entry = MockConfigEntry(domain=DOMAIN, data=_options_entry_data(), version=1)
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry


async def test_options_flow_rejects_bad_credentials(
    recorder_mock, hass, monkeypatch, mock_datadis
):
    """A rejected login must not overwrite the stored password."""
    entry = await _options_entry(hass, mock_datadis)
    calls = []

    async def fake_login(session, username, password):
        calls.append((username, password))
        return None

    monkeypatch.setattr(config_flow, "async_login", fake_login)

    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {"datadis_user": "new-user", "datadis_password": "bad"},
    )

    assert result["type"] == "form"
    assert result["errors"] == {"base": "cannot_connect"}
    assert calls == [("new-user", "bad")]
    assert entry.options == {}
    assert entry.data["datadis_password"] == "old-pass"


async def test_options_flow_blank_fields_keep_stored_values_without_login(
    recorder_mock, hass, monkeypatch, mock_datadis
):
    entry = await _options_entry(hass, mock_datadis)
    calls = []

    async def fake_login(session, username, password):
        calls.append((username, password))
        return "tok"

    monkeypatch.setattr(config_flow, "async_login", fake_login)

    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(result["flow_id"], {})

    assert result["type"] == "create_entry"
    assert calls == []  # nothing changed → no API call
    await hass.async_block_till_done()
    assert entry.options["datadis_user"] == "old-user"
    assert entry.options["datadis_password"] == "old-pass"
    assert entry.options[CONF_ESIOS_TOKEN] == "old-token"
    assert entry.options[CONF_CUPS] == "ES0012345678901234567890"


async def test_options_flow_token_only_update_skips_datadis_login(
    recorder_mock, hass, monkeypatch, mock_datadis
):
    entry = await _options_entry(hass, mock_datadis)
    calls = []

    async def fake_login(session, username, password):
        calls.append((username, password))
        return "tok"

    monkeypatch.setattr(config_flow, "async_login", fake_login)

    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {CONF_ESIOS_TOKEN: "new-esios-token"}
    )

    assert result["type"] == "create_entry"
    assert calls == []
    await hass.async_block_till_done()
    assert entry.options[CONF_ESIOS_TOKEN] == "new-esios-token"
    assert entry.options["datadis_password"] == "old-pass"
    assert entry.runtime_data.esios_token == "new-esios-token"


def test_options_flow_is_registered_on_the_config_flow():
    flow = config_flow.EnchufadoConfigFlow.async_get_options_flow(None)
    assert isinstance(flow, config_flow.EnchufadoOptionsFlow)
