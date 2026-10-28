"""Fake aiohttp plumbing for offline tests.

All HTTP in the integration goes through HA client sessions; tests install
`install_fake_session` or `patch_clientsession` to route requests deterministically.
"""
import os
import re
from typing import Any

import aiohttp


class FakeResponse:
    """Minimal stand-in for aiohttp.ClientResponse (async context manager)."""

    def __init__(self, status: int = 200, json_data: Any = None, text: str = "",
                 headers: dict | None = None):
        self.status = status
        self._json = json_data
        self._text = text
        self.headers = headers or {}

    async def json(self, content_type: Any = None) -> Any:
        if self._json is None:
            if self._text:
                # Real aiohttp with content_type=None attempts a decode and
                # raises a JSON decode error on garbage bodies.
                import json as _json
                _json.loads(self._text)  # raises ValueError on non-JSON
            raise aiohttp.ContentTypeError(None, None)
        return self._json

    async def text(self) -> str:
        return self._text if self._text else (
            str(self._json) if self._json is not None else ""
        )

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False


class FakeSession:
    """Routes requests to scripted responses; records every call made."""

    def __init__(self, routes: list, calls: list, closed: list | None = None):
        self._routes = routes
        self.calls = calls
        self._closed = closed if closed is not None else []
        self._manager: Any = None

    def _match(self, method: str, url: str, params: dict | None, **kwargs):
        self.calls.append(
            {"method": method, "url": url, "params": params or {}, "kwargs": kwargs}
        )
        for route in self._routes:
            if route["method"] != method:
                continue
            if not re.search(route["url"], url):
                continue
            handler = route["handler"]
            if callable(handler):
                return handler(url=url, params=params or {}, kwargs=kwargs)
            return handler
        raise AssertionError(f"unexpected request: {method} {url} params={params}")

    def get(self, url, params=None, headers=None, **kwargs):
        return self._match("GET", str(url), params, headers=headers, **kwargs)

    def post(self, url, data=None, json=None, headers=None, **kwargs):
        return self._match(
            "POST", str(url), data if isinstance(data, dict) else None,
            json=json, headers=headers, **kwargs,
        )

    async def close(self):
        self._closed.append(True)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    @property
    def closed(self):
        return bool(self._closed)


class FakeSessionManager:
    """Replacement for session factory call — returns a FakeSession."""

    def __init__(self, session: FakeSession):
        self._session = session
        self.timeouts: list = []
        self.created = 0

    def __call__(self, *args, **kwargs):
        self.created += 1
        if "timeout" in kwargs:
            self.timeouts.append(kwargs["timeout"])
        return self._session


def use_data_path(coordinator, path) -> None:
    """Point a coordinator at an isolated flat data directory (tests only).

    Production keeps one directory per entry (<config>/enchufado/<entry_id>),
    so the three derived paths must move together: changing user_files_path
    alone would leave the CSV reads and writes pointing at different files.
    """
    path = str(path)
    coordinator.user_files_path = path
    coordinator.energy_file = os.path.join(path, "energy_data.csv")
    coordinator.billing_periods_file = os.path.join(path, "billing_periods.csv")
    coordinator.datadis.user_files_path = path


def route(method: str, url_pattern: str, handler) -> dict:
    """One routing rule: handler is a FakeResponse or a callable(request)->FakeResponse."""
    return {"method": method, "url": url_pattern, "handler": handler}


def patch_clientsession(monkeypatch, session) -> None:
    """Replace async_create_clientsession (and async_get_clientsession) with session."""
    from custom_components.enchufado import config_flow, coordinator, datadis, ree

    factory = getattr(session, "_manager", None) or (lambda *args, **kwargs: session)
    monkeypatch.setattr(coordinator, "async_create_clientsession", factory)
    monkeypatch.setattr(datadis, "async_create_clientsession", factory)
    monkeypatch.setattr(ree, "async_create_clientsession", factory)
    monkeypatch.setattr(config_flow, "async_get_clientsession", lambda *args, **kwargs: session)


def install_fake_session(monkeypatch, routes: list) -> dict:
    """Patch session factories with a router. Returns {'calls': [...], 'manager': ...}."""
    calls: list = []
    closed: list = []
    session = FakeSession(routes, calls, closed)
    manager = FakeSessionManager(session)
    session._manager = manager
    monkeypatch.setattr(aiohttp, "ClientSession", manager)
    patch_clientsession(monkeypatch, session)
    return {"calls": calls, "session": session, "manager": manager, "closed": closed}


class FakeRecorderInstance:
    """Minimal recorder stand-in for HA's statistics helpers.

    ``async_add_external_statistics`` resolves the recorder through
    ``get_instance(hass)``, which reads ``hass.data[DATA_INSTANCE]``. Without
    this object the helpers raise AttributeError on a fake hass and every
    statistics assertion fails for the wrong reason.
    """

    def __init__(self, hass):
        self.hass = hass

    async def async_add_executor_job(self, fn, *args):
        """Delegate to the fake hass so recorder reads stay inline."""
        return await self.hass.async_add_executor_job(fn, *args)

    def async_import_statistics(self, metadata, statistics, table=None):
        self.hass.external_stats.append((metadata, list(statistics)))


def fake_recorder_hass_data(hass) -> dict:
    """Return a ``hass.data`` mapping whose recorder instance is a fake."""
    from homeassistant.helpers.recorder import DATA_INSTANCE

    return {DATA_INSTANCE: FakeRecorderInstance(hass)}
